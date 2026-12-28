#!/usr/bin/env python3
"""Is a new policy at least as good as the one we have? Runs both on the same cases and ends in a verdict.

    python gate.py synthetic                    # gates/synthetic.yaml. Runs whatever has not run yet

A gate is registered before its candidate runs. Its file names the suite, the two policies, what is measured, and
the margin: how much worse the candidate may be before it matters. The first start writes that into the folder of the
gate (runs/gates/<name>/registered.json) and it can no longer be changed: other terms are another gate. The run of the
candidate carries the hash of the registration, so a result that was there before cannot be used.

  1. The recorded driver drives the suite. A case in which even that fails is left out for both policies. If
     it is more than one in twenty, the evaluation is at fault and the gate stops.
  2. The baseline runs. With `measure: auto`, failed cases are counted if it fails in at least one in ten, and
     scores are compared if it does not: a policy that hardly ever fails cannot be told apart by its failures.
  3. If the gate has a `screen`, an open-loop suite, the candidate runs there first, and the gate stops if it is
     clearly worse than constant velocity. Doing well in open loop counts for nothing.
  4. The candidate runs, and the two are compared drive by drive.

The difference is the candidate's share of failed cases minus the baseline's (or the baseline's score minus the
candidate's), averaged over drives, since clips of one drive resemble each other. Its interval decides:

  fail           the whole interval lies above zero: the candidate is worse
  pass           it does not, its upper end is at most the margin, and there are enough drives for that to count
  inconclusive   anything else. This is a result, and it is not a pass

A candidate that is worse by the margin passes in at most 2.5% of all tries (interval()). That is for one try: whoever
sends one version after the other to the same gate will get one through at some time, so the verdict says how many
there were before. The exit code is 0 for pass, 10 for fail, 11 for inconclusive and 12 when the gate was stopped. With
`--expect fail` it is 0 for fail, and 1 for all others.
"""
from __future__ import annotations

import argparse
import math
import json
import os
import sys
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple

import numpy as np

import provenance
import registry
import run_suite
import suites

HERE = os.path.dirname(os.path.abspath(__file__))
GATES = os.path.join(HERE, "gates")
RECORDED, SIMPLE = "replay_human", "constant_velocity"
MEASURES = {"failed": "share of failed cases", "score": "score"}
COUNT_FAILURES_FROM = 0.10              # as often the baseline has to fail for `auto` to count failures
RECORDED_MAY_FAIL = 0.05
LARGEST_MARGIN = 0.20
# How many standard errors away from the observed difference the interval ends. See interval().
CRITICAL, FEWEST_DRIVES = 2.15, 40
EXIT = {"pass": 0, "fail": 10, "inconclusive": 11, "stopped": 12}       # 1 and 2 are what Python ends with on an error


class GateError(ValueError):
    """The gate is not described as it has to be, or it was registered with other terms."""


# ── the interval ─────────────────────────────────────────────────────────────────────────

def distance(d: np.ndarray, mean: float) -> float:
    """How many standard errors the differences `d` lie above the hypothesis that their true mean is `mean`.

    The standard error is the larger of two: the one of the differences as they are, and the one they would
    have if the hypothesis were true. For the second, take the distribution on [-1, 1] that has this mean and makes
    the observed differences most likely. It counts the failures that have to be out there if the candidate is so
    much worse, even if none has been seen. For cases that only fail or do not, this is Tango's test for paired
    shares (Statistics in Medicine 17, 1998)."""
    d = np.asarray(d, float)
    observed, n = d.mean(), len(d)
    if observed > mean:
        return -distance(-d, -mean)
    if observed == mean:
        return 0.0
    if mean >= 1.0:
        return -math.inf
    x, room = d - mean, 1.0 - mean      # of the likeliest distribution, x has the weight 1 / (n (1 - a x))
    low, high = 0.0, 1.0 / room
    with np.errstate(divide="ignore", invalid="ignore"):
        unseen = not (d >= 1.0).any() and np.mean(x / (1.0 - high * x)) < 0.0
        for _ in range(0 if unseen else 60):
            a = (low + high) / 2
            low, high = (a, high) if np.mean(x / (1.0 - a * x)) < 0.0 else (low, a)
    weights = 1.0 / (n * (1.0 - (high if unseen else low) * x))
    expected = float((weights * x * x).sum() + max(0.0, 1.0 - weights.sum()) * room * room)
    return (observed - mean) * math.sqrt(n / max(expected, d.var()))


def interval(d: Sequence[float]) -> Tuple[float, float]:
    """The means that the differences do not contradict: a 95% interval for the true difference.

    The usual interval, mean +- 1.96 standard errors, is wrong where it matters most. If a candidate gains a little in
    most drives and crashes in a few, it passes far too often, because the few are easily missed. This one ends
    where distance() reaches CRITICAL. That is somewhat more than 1.96, so that a candidate which is worse by the
    margin passes in at most 2.5% of the cases for any number of drives a pass is given for (fewest_drives), and for any
    distribution of the differences that a search has found (test_gate.py)."""
    d = np.asarray(d, float)

    def upper(d):
        low, high = float(d.mean()), 1.0
        for _ in range(50):
            middle = (low + high) / 2
            low, high = (middle, high) if distance(d, middle) > -CRITICAL else (low, middle)
        return high
    return -upper(-d), upper(d)


def fewest_drives(margin: float) -> int:
    """With fewer drives, a candidate that fails this much more often would too often show no failure at all."""
    return max(FEWEST_DRIVES, math.ceil(CRITICAL ** 2 * (1 - margin) / margin - 1e-9))


# ── the comparison ───────────────────────────────────────────────────────────────────────

def _per_case(rows: Sequence[dict], measure: str) -> Dict[str, dict]:
    """episode_id -> its drive, and the mean over the seeds. Cases that nobody can judge are not in it."""
    found: Dict[str, dict] = {}
    for row in rows:
        if row["failed"] is not None:
            case = found.setdefault(row["episode_id"], {"drive": row["drive_id"], "situation": row["situation"], "values": []})
            case["values"].append(float(row[measure]))
    return {key: {**case, "value": sum(case["values"]) / len(case["values"])} for key, case in found.items()}


def _per_drive(cases: Dict[str, dict], values: Dict[str, float]) -> List[float]:
    drives: Dict[str, list] = {}
    for key, value in values.items():
        drives.setdefault(cases[key]["drive"], []).append(value)
    return [sum(v) / len(v) for v in drives.values()]


def compare(candidate: Sequence[dict], baseline: Sequence[dict], measure: str, margin: float,
            leave_out: FrozenSet[str] = frozenset()) -> dict:
    """The verdict from the rows of two complete runs on one suite (run_suite.run)."""
    ours, theirs = _per_case(candidate, measure), _per_case(baseline, measure)
    both = [key for key in theirs if key in ours and key not in leave_out]
    out = {"measure": measure, "margin": margin, "cases": len(both), "drives": 0, "left_out": len(leave_out),
           "not_in_both": len((set(ours) ^ set(theirs)) - leave_out), "candidate": None, "baseline": None, "worse_by": None,
           "interval": None}
    if not both:
        return {**out, "verdict": "inconclusive", "why": "the two runs share no case"}
    sign = 1.0 if measure == "failed" else -1.0
    worse = np.array(_per_drive(theirs, {k: sign * (ours[k]["value"] - theirs[k]["value"]) for k in both}))
    low, high = interval(worse)
    needed, n = fewest_drives(margin), len(worse)
    out.update(drives=n, worse_by=float(worse.mean()), interval=[low, high],
               candidate=float(np.mean(_per_drive(theirs, {k: ours[k]["value"] for k in both}))),
               baseline=float(np.mean(_per_drive(theirs, {k: theirs[k]["value"] for k in both}))))
    if low > 0:
        return {**out, "verdict": "fail", "why": f"it is worse, by at least {_points(low)}"}
    if high <= margin and n >= needed:
        return {**out, "verdict": "pass", "why": (f"it is better, by at least {_points(-high)}" if high < 0 else
                                                  f"it is at most {_points(high)} worse, and {_points(margin)} are allowed")}
    if high <= margin:
        return {**out, "verdict": "inconclusive", "why": f"{n} drives are too few: a margin of {_points(margin)} takes {needed}"}
    room = margin - out["worse_by"]
    more = "" if room <= 0 else (
        f". If the difference stays as it is, about {max(needed, math.ceil(n * ((high - out['worse_by']) / room) ** 2))} "
        "drives are enough for a pass")
    return {**out, "verdict": "inconclusive",
            "why": f"it could be {_points(high)} worse, and only {_points(margin)} are allowed{more}"}


def _points(share: float) -> str:
    return f"{100 * share:.1f} points"


# ── a gate ───────────────────────────────────────────────────────────────────────────────

FORM = {"name": (str, registry.NEEDED), "question": (registry.TEXT, None), "suite": (str, registry.NEEDED),
        "baseline": (str, registry.NEEDED), "candidate": (str, registry.NEEDED),
        "measure": (("auto", *MEASURES), "auto"),
        "margin": ({"failed": ((*registry.NUMBER, None), None), "score": ((*registry.NUMBER, None), None)}, registry.NEEDED),
        "seeds": (int, 1), "screen": (registry.TEXT, None)}


def names() -> List[str]:
    return sorted(f[:-len(".yaml")] for f in os.listdir(GATES) if f.endswith(".yaml"))


def load(name: str) -> dict:
    """The terms of a gate, checked: from gates/<name>.yaml, or from this file."""
    import yaml

    path = name if name.endswith(".yaml") else os.path.join(GATES, f"{name}.yaml")
    if not os.path.exists(path):
        raise GateError(f"there is no gate {name!r}, only {names()}")
    with open(path, encoding="utf-8") as fh:
        try:
            gate = registry._filled(yaml.safe_load(fh), FORM, path)
        except registry.SheetError as error:
            raise GateError(str(error)) from error
    if gate["name"] != os.path.basename(path)[:-len(".yaml")]:
        raise GateError(f"{path} is about the gate {gate['name']!r}")
    for measure in MEASURES if gate["measure"] == "auto" else (gate["measure"],):
        margin = gate["margin"][measure]
        if margin is None or not 0 < margin <= LARGEST_MARGIN:
            raise GateError(f"{path}: the margin for {measure!r} is {margin}, and has to be above 0 and at most {LARGEST_MARGIN}")
    if gate["seeds"] < 1:
        raise GateError(f"{path}: {gate['seeds']} seeds")
    suite = suites.load(gate["suite"])
    if suite["level"] == "open_loop":
        raise GateError(f"{path}: {gate['suite']} is an open-loop suite. No policy is let through for what it plans, only for "
                        "how it drives: give a closed-loop suite, and this one as `screen`")
    if gate["screen"] and suites.load(gate["screen"])["level"] != "open_loop":
        raise GateError(f"{path}: the screen has to be an open-loop suite")
    for role in ("baseline", "candidate"):
        for name in filter(None, (gate["suite"], gate["screen"])):
            run_suite.suited(suites.load(name), registry.policy(gate[role]))
    return {**gate, "suite_sha256": suite["sha256"], "screen_sha256": suites.load(gate["screen"])["sha256"] if gate["screen"] else None,
            "critical": CRITICAL}


def register(gate: dict, folder: str) -> dict:
    """Write down the terms before anything runs, or make sure that they are still the same."""
    path = os.path.join(folder, "registered.json")
    digest = provenance.text_hash({k: v for k, v in gate.items() if k != "question"})
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            before = json.load(fh)
        if before["sha256"] != digest:
            other = sorted(k for k in {*gate, *before["gate"]} - {"question"} if gate.get(k) != before["gate"].get(k))
            raise GateError(f"the gate {gate['name']!r} was registered on {before['at']} with other terms ({', '.join(other)}). "
                            "Give it another name to ask another question")
        return before
    os.makedirs(folder, exist_ok=True)
    registered = {"gate": gate, "sha256": digest, "at": provenance.now(), "commit": provenance.commit()}
    run_suite.write_json(path, registered)
    return registered


class _Stop(Exception):
    pass


def decide(gate: dict, *, runs: str = run_suite.RUNS, baseline: Optional[dict] = None, candidate: Optional[dict] = None,
           say=print, **places) -> dict:
    """Run what is missing, compare, and return what is written to runs/gates/<name>/verdict.json. `baseline` and
    `candidate` say where these two run (policy_python, policy_at), `places` where everything else does."""
    folder = os.path.join(runs, "gates", gate["name"])
    registered = register(gate, folder)
    suite, screen = suites.load(gate["suite"]), suites.load(gate["screen"]) if gate["screen"] else None
    where = {"baseline": baseline or {}, "candidate": candidate or {}, "screen_candidate": candidate or {}}
    out = {"gate": gate["name"], "sha256": registered["sha256"], "registered_at": registered["at"], "verdict": "stopped",
           "why": None, "suite": gate["suite"], "suite_sha256": gate["suite_sha256"], "release": suite.get("release"),
           "level": suite["level"], "baseline_policy": gate["baseline"], "candidate_policy": gate["candidate"], "seeds": gate["seeds"],
           "runs": {}, "screen": None, "result": None, "situations": {},
           "remarks": [suite["note"]] if suite.get("note") else [], "earlier": [], "finished_at": None}

    def drive(role: str, name: str, suite: dict, **more) -> dict:
        done = run_suite.run(suite, name, seeds=gate["seeds"], runs=runs, **{**places, **where.get(role, {}), **more})
        out["runs"][role] = done["run_id"]
        out["remarks"] += [r for r in (*(f"{name}: {x}" for x in done["remarks"]), *done["checks"]["dataset"]["remarks"]) if r not in out["remarks"]]
        if not done["complete"]:
            raise _Stop(f"the run of {name} on {suite['name']} is incomplete ({done['missing']}). Start the gate again "
                        "to repeat what is missing. If a case never gets through, its clip has to be left out, in another suite")
        return done

    def name_of(share: float, measure: str) -> str:
        return f"{100 * share:.1f}%" if measure == "failed" else f"{share:.3f}"

    try:
        recorded = drive("recorded", RECORDED, suite)
        unfit = frozenset(r["episode_id"] for r in recorded["rows"] if r["failed"])
        say(f"  recorded driver   fails in {len(unfit)} of {len(suite['cases'])} cases" + (", which are left out" if unfit else ""))
        if len(unfit) > RECORDED_MAY_FAIL * len(suite["cases"]):
            raise _Stop(f"the recorded driver fails in {len(unfit)} of {len(suite['cases'])} cases: something is wrong with the "
                        "suite or with the simulation, and no policy can be judged by it")
        ruler = drive("baseline", gate["baseline"], suite)
        measure = gate["measure"]
        if measure == "auto":
            often = compare(ruler["rows"], ruler["rows"], "failed", LARGEST_MARGIN, unfit)["baseline"]
            measure = "failed" if often is not None and often >= COUNT_FAILURES_FROM else "score"
        gold = f" of the Gold release {suite['release']}" if suite.get("release") else ""
        say(f"  baseline          {gate['baseline']} on {suite['name']}{gold}; measured is the {MEASURES[measure]}")

        if screen:
            sheet = registry.policy(gate["candidate"])
            length = run_suite.plan_length(screen, sheet)
            ours = drive("screen_candidate", gate["candidate"], screen, registration=registered["sha256"], **length)
            simple = drive("screen_constant_velocity", SIMPLE, screen, **length)
            seen = compare(ours["rows"], simple["rows"], "score", LARGEST_MARGIN)
            out["screen"] = {**seen, "stops": seen["verdict"] == "fail", "suite": screen["name"], **length}
            say(f"  open loop         {gate['candidate']} {seen['candidate']:.3f}, {SIMPLE} {seen['baseline']:.3f}: " + (
                "worse, so there is no need to go on" if out["screen"]["stops"] else "no reason to stop"))
            if out["screen"]["stops"]:
                raise _Stop(f"in open loop it is worse than {SIMPLE}, by at least {seen['interval'][0]:.3f}")

        new = drive("candidate", gate["candidate"], suite, registration=registered["sha256"])
        result = compare(new["rows"], ruler["rows"], measure, gate["margin"][measure], unfit)
        out.update(result=result, verdict=result["verdict"], why=result["why"])
        say(f"  closed loop       {result['drives']} drives, {result['cases']} cases: {gate['candidate']} "
            f"{name_of(result['candidate'], measure)}, {gate['baseline']} {name_of(result['baseline'], measure)}")
        if new["adapted"] != ruler["adapted"]:
            out["remarks"] += [f"{r['policy']} runs adapted: {', '.join(r['adapted'])}" for r in (new, ruler) if r["adapted"]]
        by = [run_suite.by_situation(r["rows"]) for r in (new, ruler)]
        for situation in by[1]:
            part = compare(by[0].get(situation, []), by[1][situation], measure, gate["margin"][measure], unfit)
            out["situations"][situation] = {k: part[k] for k in ("drives", "cases", "candidate", "baseline", "worse_by", "interval")}
    except _Stop as stop:
        out["why"] = str(stop)
    path = os.path.join(folder, "verdict.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            before = json.load(fh)
        out["earlier"] = before["earlier"]
        if before["tried"] and before["tried"] != _tried(out):
            out["earlier"] = [*before["earlier"], {k: v for k, v in before.items() if k != "earlier"}]
    out.update(tried=_tried(out), finished_at=provenance.now())
    if out["earlier"]:
        out["remarks"].append(f"this gate has judged {len(out['earlier'])} other version(s) of {gate['candidate']} before. With "
                              "every further one it becomes more likely that a worse policy passes by luck")
    run_suite.write_json(path, out)
    return {**out, "folder": folder}


def _tried(done: dict) -> Optional[str]:
    """The run of the candidate that has been judged, if one has."""
    if done["result"]:
        return done["runs"]["candidate"]
    return done["runs"]["screen_candidate"] if (done["screen"] or {}).get("stops") else None


def report(gate: dict, done: dict):
    result = done["result"]
    if result:
        unit = (lambda v: f"{100 * v:+.1f}")
        for name, part in done["situations"].items():
            print(f"    {name:<16.16}" + ("no case in both" if part["worse_by"] is None else
                                          f"{part['drives']:4d} drives  {unit(part['worse_by']):>7} points"))
        low, high = result["interval"]
        print(f"  difference        {unit(result['worse_by'])} points (above zero is worse), 95% interval {unit(low)} to {unit(high)}, "
              f"margin {unit(result['margin'])}")
        if result["not_in_both"]:
            print(f"  not in both       {result['not_in_both']} cases: their clips have been withdrawn in between")
    for remark in done["remarks"]:
        print(f"  note              {remark}")
    print(f"\n{done['verdict'].upper()}: {gate['candidate']} against {gate['baseline']}: {done['why']}\n"
          f"{os.path.join(done['folder'], 'verdict.json')}")


def main(arguments: Optional[Sequence[str]] = None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gate", help="its name in gates/, or a file")
    ap.add_argument("--expect", choices=sorted(EXIT), help="exit with 0 if this is the verdict, and with 1 if it is another")
    for role in ("baseline", "candidate"):
        ap.add_argument(f"--{role}-python", help=f"the interpreter that has the {role}'s libraries")
        ap.add_argument(f"--{role}-at", help=f"host:port of a server that runs the {role} already")
    run_suite.add_places(ap, policy=False)
    a = ap.parse_args(arguments)
    try:
        gate = load(a.gate)
        print(f"{gate['name']}: is {gate['candidate']} at least as good as {gate['baseline']}?", flush=True)
        done = decide(gate, say=lambda text: print(text, flush=True), **run_suite.places(a, policy=False), **{
            role: {"policy_python": getattr(a, f"{role}_python"), "policy_at": getattr(a, f"{role}_at")}
            for role in ("baseline", "candidate")})
    except (GateError, RuntimeError, suites.SuiteError, registry.SheetError) as error:
        print(error, file=sys.stderr)
        sys.exit(2)
    report(gate, done)
    sys.exit(EXIT[done["verdict"]] if a.expect is None else int(done["verdict"] != a.expect))


if __name__ == "__main__":
    main()
