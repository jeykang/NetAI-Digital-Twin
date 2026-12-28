#!/usr/bin/env python3
"""Is a new policy at least as good as the one we have? Runs both on the same cases and ends in a verdict.

    python gate.py synthetic                    # gates/synthetic.yaml. Runs whatever has not run yet

A gate is registered before its candidate runs. Its file names the suite, the two policies, what is measured, and
the margin: how much worse the candidate may be before it matters. The first start writes that into the folder of the
gate (runs/gates/<name>/registered.json) and it can no longer be changed: other terms are another gate. The run of the
candidate carries the hash of the registration, so a result that was there before cannot be used.

  1. The recorded driver drives the suite. A case in which even that fails, or that the simulator cannot finish with it,
     is left out for both policies. If it is more than one in twenty, the evaluation is at fault and the gate stops.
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

A candidate that is worse by the margin passes in at most 2.5% of all tries (intervals.py). That is for one try: whoever
sends one version after the other to the same gate will get one through at some time, so the verdict says how many
there were before.

The same comparison is made for every class of clips (classes.py). It is reported and decides nothing. Beside the verdict
lies a page with the classes and the scenes behind them (scorecard.py).

The exit code is 0 for pass, 10 for fail, 11 for inconclusive and 12 when the gate was stopped. With `--expect fail` it is
0 for fail, and 1 for all others.
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from typing import Dict, FrozenSet, List, Optional, Sequence

import numpy as np

import classes
import registered
import registry
import run_suite
import scorecard
import suites
from intervals import CRITICAL, fewest_drives, interval
from registered import LARGEST_MARGIN, MEASURES, RECORDED, points, signed, value

HERE = os.path.dirname(os.path.abspath(__file__))
GATES = os.path.join(HERE, "gates")
SIMPLE = "constant_velocity"
COUNT_FAILURES_FROM = 0.10              # as often the baseline has to fail for `auto` to count failures
EXIT = {"pass": 0, "fail": 10, "inconclusive": 11, "stopped": 12}       # 1 and 2 are what Python ends with on an error

GateError = registered.TermsError


# ── the comparison ───────────────────────────────────────────────────────────────────────

def compare(candidate: Sequence[dict], baseline: Sequence[dict], measure: str, margin: float,
            leave_out: FrozenSet[str] = frozenset(), critical: float = CRITICAL) -> dict:
    """The verdict from the rows of two complete runs on one suite (run_suite.run)."""
    ours, theirs = classes.per_case(candidate, measure), classes.per_case(baseline, measure)
    both = [key for key in theirs if key in ours and key not in leave_out]
    out = {"measure": measure, "margin": margin, "cases": len(both), "drives": 0, "left_out": len(leave_out),
           "not_in_both": len((set(ours) ^ set(theirs)) - leave_out), "candidate": None, "baseline": None, "worse_by": None,
           "interval": None}
    if not both:
        return {**out, "verdict": "inconclusive", "why": "the two runs share no case"}
    sign = 1.0 if measure == "failed" else -1.0
    worse = np.array(classes.per_drive(theirs, {k: sign * (ours[k]["value"] - theirs[k]["value"]) for k in both}))
    low, high = interval(worse, critical)
    needed, n = fewest_drives(margin, critical), len(worse)
    out.update(drives=n, worse_by=float(worse.mean()), interval=[low, high],
               candidate=float(np.mean(classes.per_drive(theirs, {k: ours[k]["value"] for k in both}))),
               baseline=float(np.mean(classes.per_drive(theirs, {k: theirs[k]["value"] for k in both}))))
    if low > 0:
        return {**out, "verdict": "fail", "why": f"it is worse, by at least {points(low)}"}
    if high <= margin and n >= needed:
        return {**out, "verdict": "pass", "why": (f"it is better, by at least {points(-high)}" if high < 0 else
                                                  f"it is at most {points(high)} worse, and {points(margin)} are allowed")}
    if high <= margin:
        return {**out, "verdict": "inconclusive", "why": f"{n} drives are too few: a margin of {points(margin)} takes {needed}"}
    room = margin - out["worse_by"]
    more = "" if room <= 0 else (
        f". If the difference stays as it is, about {max(needed, math.ceil(n * ((high - out['worse_by']) / room) ** 2))} "
        "drives are enough for a pass")
    return {**out, "verdict": "inconclusive",
            "why": f"it could be {points(high)} worse, and only {points(margin)} are allowed{more}"}


def by_class(suite: dict, candidate: Sequence[dict], baseline: Sequence[dict], measure: str, margin: float,
             leave_out: FrozenSet[str] = frozenset()) -> List[dict]:
    """The same comparison for each class of the suite (classes.py), the first of which is the whole suite. `says` is what
    can be told of a class: "worse", "better", "within the margin", or that it has "too few drives" to tell."""
    out = []
    for part in classes.split(suite):
        found = compare(classes.rows_in(part, candidate), classes.rows_in(part, baseline), measure, margin, leave_out, part["critical"])
        low, high = found["interval"] or (None, None)
        says = "too few drives" if low is None else "worse" if low > 0 else "better" if high < 0 else (
            "within the margin" if found["verdict"] == "pass" else "too few drives")
        out.append({**{k: part[k] for k in ("aspect", "class", "position")}, "says": says,
                    **{k: found[k] for k in ("drives", "cases", "candidate", "baseline", "worse_by", "interval")}})
    return out


def scenes(suite: dict, candidate: Sequence[dict], baseline: Sequence[dict], measure: str,
           leave_out: FrozenSet[str] = frozenset()) -> List[dict]:
    """The cases that were compared, with what was known about the clip and how it ended for each of the two. Those come first in
    which the candidate did worse. `fails` says for whom at least one seed failed: candidate, baseline, both or neither."""
    ours, theirs = registered.endings(candidate), registered.endings(baseline)
    sign, out = 1.0 if measure == "failed" else -1.0, []
    for case in suite["cases"]:
        key, about = case["episode_id"], suite["clips"][case["clip_id"]]
        if key not in ours or key not in theirs or key in leave_out:
            continue
        new, old = ours[key], theirs[key]
        out.append({"episode_id": key, "clip_id": case["clip_id"], "drive_id": about["drive"], "takeover_us": case["takeover_us"],
                    "fails": ("both" if old["failed"] else "candidate") if new["failed"] else "baseline" if old["failed"] else "neither",
                    "worse_by": sign * (new[measure] - old[measure]), **{k: about.get(k) for k in classes.ASPECTS},
                    "classes": classes.of_clip(about), "candidate": new, "baseline": old})
    return sorted(out, key=lambda scene: (-scene["worse_by"], scene["fails"] == "neither"))


# ── a gate ───────────────────────────────────────────────────────────────────────────────

FORM = {"name": (str, registry.NEEDED), "question": (registry.TEXT, None), "suite": (str, registry.NEEDED),
        "baseline": (str, registry.NEEDED), "candidate": (str, registry.NEEDED),
        "measure": (("auto", *MEASURES), "auto"),
        "margin": ({"failed": ((*registry.NUMBER, None), None), "score": ((*registry.NUMBER, None), None)}, registry.NEEDED),
        "seeds": (int, 1), "screen": (registry.TEXT, None)}


def names() -> List[str]:
    return registered.names(GATES)


def load(name: str) -> dict:
    """The terms of a gate, checked: from gates/<name>.yaml, or from this file."""
    gate, path = registered.read(name, GATES, FORM, "gate")
    for measure in MEASURES if gate["measure"] == "auto" else (gate["measure"],):
        registered.check_margin(path, measure, gate["margin"][measure])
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


def decide(gate: dict, *, runs: str = run_suite.RUNS, baseline: Optional[dict] = None, candidate: Optional[dict] = None,
           say=print, **places) -> dict:
    """Run what is missing, compare, and return what is written to runs/gates/<name>/verdict.json. `baseline` and
    `candidate` say where these two run (policy_python, policy_at), `places` where everything else does."""
    folder = os.path.join(runs, "gates", gate["name"])
    asked = registered.register(gate, folder, "gate")
    suite, screen = suites.load(gate["suite"]), suites.load(gate["screen"]) if gate["screen"] else None
    where = {"baseline": baseline or {}, "candidate": candidate or {}, "screen_candidate": candidate or {}}
    out = {"gate": gate["name"], "sha256": asked["sha256"], "registered_at": asked["at"], "verdict": "stopped",
           "why": None, "suite": gate["suite"], "suite_sha256": gate["suite_sha256"], "release": suite.get("release"),
           "level": suite["level"], "baseline_policy": gate["baseline"], "candidate_policy": gate["candidate"], "seeds": gate["seeds"],
           "runs": {}, "screen": None, "result": None, "classes": [], "scenes": [],
           "remarks": [suite["note"]] if suite.get("note") else [], "earlier": [], "finished_at": None}

    undrivable: Dict[str, str] = {}

    def drive(role: str, name: str, suite: dict, **more) -> dict:
        return registered.run(out, "gate", role, name, suite, undrivable, seeds=gate["seeds"], runs=runs, **{**places, **where.get(role, {}), **more})

    try:
        unfit = registered.unfit(drive("recorded", RECORDED, suite), suite, say)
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
            ours = drive("screen_candidate", gate["candidate"], screen, registration=asked["sha256"], **length)
            simple = drive("screen_constant_velocity", SIMPLE, screen, **length)
            seen = compare(ours["rows"], simple["rows"], "score", LARGEST_MARGIN)
            out["screen"] = {**seen, "stops": seen["verdict"] == "fail", "suite": screen["name"], **length}
            say("  open loop         " + (f"{gate['candidate']} {seen['candidate']:.3f}, {SIMPLE} {seen['baseline']:.3f}: " + (
                "worse, so there is no need to go on" if out["screen"]["stops"] else "no reason to stop") if seen["cases"] else seen["why"]))
            if out["screen"]["stops"]:
                raise registered.Stop(f"in open loop it is worse than {SIMPLE}, by at least {seen['interval'][0]:.3f}")

        new = drive("candidate", gate["candidate"], suite, registration=asked["sha256"])
        result = compare(new["rows"], ruler["rows"], measure, gate["margin"][measure], unfit)
        out.update(result=result, verdict=result["verdict"], why=result["why"],
                   classes=by_class(suite, new["rows"], ruler["rows"], measure, gate["margin"][measure], unfit),
                   scenes=scenes(suite, new["rows"], ruler["rows"], measure, unfit))
        if result["cases"]:
            say(f"  closed loop       {result['drives']} drives, {result['cases']} cases: {gate['candidate']} "
                f"{value(result['candidate'], measure)}, {gate['baseline']} {value(result['baseline'], measure)}")
        if new["adapted"] != ruler["adapted"]:
            out["remarks"] += [f"{r['policy']} runs adapted: {', '.join(r['adapted'])}" for r in (new, ruler) if r["adapted"]]
        if new["converted"] != ruler["converted"]:
            out["remarks"].append(f"the images are converted for {' and '.join(r['policy'] for r in (new, ruler) if r['converted'])}. So this "
                                  f"says which one drives better with the cameras of {suite['dataset']}, not which one is the better policy")
    except registered.Stop as stop:
        out["why"] = str(stop)
    return registered.remember(out, folder, _tried(out), f"this gate has judged {{}} other version(s) of {gate['candidate']} before. With "
                                                         "every further one it becomes more likely that a worse policy passes by luck")


def _tried(done: dict) -> Optional[str]:
    """The run of the candidate that has been judged, if one has."""
    if done["result"]:
        return done["runs"]["candidate"]
    return done["runs"]["screen_candidate"] if (done["screen"] or {}).get("stops") else None


def report(gate: dict, done: dict):
    result = done["result"]
    if result and result["cases"]:
        wide = [max(len(gate[who]), 6) for who in ("candidate", "baseline")]

        def cells(part):
            if not part["cases"]:
                return f"{0:6d}"
            low, high = part["interval"]
            values = "".join(f"  {value(part[who], result['measure']):>{w}}" for who, w in zip(("candidate", "baseline"), wide))
            return f"{part['drives']:6d}{values}  {signed(part['worse_by']):>6} {f'({signed(low)} to {signed(high)})':<18}  {part['says']}"

        low, high = result["interval"]
        print(f"  difference        {signed(result['worse_by'])} points (above zero is worse), 95% interval {signed(low)} to {signed(high)}, "
              f"margin {signed(result['margin'])}")
        if result["not_in_both"]:
            print(f"  not in both       {result['not_in_both']} cases: their clips have been withdrawn in between")
        lines = classes.lines(done["classes"], cells)
        if lines:
            print(f"{'':18}{'drives':>6}" + "".join(f"  {gate[who]:>{w}}" for who, w in zip(("candidate", "baseline"), wide)) + "  difference (interval)")
            print("\n".join(lines))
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
    try:
        print(scorecard.write(done["folder"], a.runs))
    except Exception as error:              # the verdict stands without it
        print(f"there is no scorecard: {type(error).__name__}: {error}", file=sys.stderr)
    sys.exit(EXIT[done["verdict"]] if a.expect is None else int(done["verdict"] != a.expect))


if __name__ == "__main__":
    main()
