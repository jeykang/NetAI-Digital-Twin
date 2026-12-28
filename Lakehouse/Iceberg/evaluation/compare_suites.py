#!/usr/bin/env python3
"""Is one suite harder than another? Runs the same policy on both and gives a verdict.

    python compare_suites.py synthetic-constant-velocity    # comparisons/synthetic-constant-velocity.yaml. Runs whatever has not run yet

This is how to test whether Gold is harder than clips picked at random (PROVING_GROUND.md, E2): the suite then holds clips from Gold,
and its control clips from outside Gold (suites.py). Harder means that this policy fails more often. Another policy may find the two
equally hard, so it gets a comparison of its own.

As in a gate, the terms are registered before anything runs (registered.py): the policy, the two suites, what is measured, and the
margin within which two suites count as equally hard. Except for their clips, the two suites must match: dataset, level, length of
the drives, and the rule for when the policy takes over. Otherwise the difference could come from there.

  1. The recorded driver drives both. Any case in which it fails, or that the simulator cannot finish with it, is left out. If these
     are more than one in twenty of a suite, the evaluation is at fault and the comparison stops.
  2. The policy drives both, and the two groups of drives are compared.

The difference is the share of failed cases in the suite minus that in the control (or the score in the control minus that in the
suite), averaged over drives, because clips from the same drive resemble each other. In a gate, both policies drive the same clips.
Here the clips differ, so chance plays a part in both suites, and more drives are needed. The interval of the difference decides
(intervals.between):

  harder         the whole interval lies above zero
  not harder     it does not, and its upper end is at most the margin. The suite may even be easier
  inconclusive   anything else, and whenever one of the two has fewer than 30 drives

In at most 2.5% of all tries, a suite that is no harder than its control is called harder, and in at most 2.5% one that is harder by
the margin is called not harder.

To see what makes a suite harder, each class of its clips (classes.py) is compared with the whole control. This is reported and
decides nothing. Beside the verdict lies a page with the classes and their scenes (scorecard.py).

The exit code is 0 for harder, 10 for not harder, 11 for inconclusive, and 12 when the comparison was stopped. With
`--expect "not harder"`, that verdict exits with 0 and all others with 1.
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Dict, FrozenSet, List, Optional, Sequence

import classes
import registered
import registry
import run_suite
import scorecard
import suites
from intervals import CRITICAL, FEWEST_OF_TWO, between
from registered import MEASURES, RECORDED, points, signed, value

HERE = os.path.dirname(os.path.abspath(__file__))
COMPARISONS = os.path.join(HERE, "comparisons")
WHO = ("suite", "control")
ALIKE = ("dataset", "level", "horizon_s", "takeover_s", "drive_s", "lead_s", "history_s")        # what the two suites must not differ in
UNSEEN = {"not_covered", "no_actors", "too_short"}      # why a clip can have no case if there is somebody in only a part of it, or nobody
FEWEST_IN_CLASS = 12        # set against a whole suite, a class with fewer drives looks harder or easier by chance too often
EXIT = {"harder": 0, "not harder": 10, "inconclusive": 11, "stopped": 12}       # 1 and 2 are what Python ends with on an error


# ── the comparison ───────────────────────────────────────────────────────────────────────

def compare(on_suite: Sequence[dict], on_control: Sequence[dict], measure: str, margin: float,
            leave_out: FrozenSet[str] = frozenset(), critical: float = CRITICAL) -> dict:
    """The verdict from the rows of two complete runs of one policy (run_suite.run), one on each suite."""
    out: dict = {"measure": measure, "margin": margin, **dict.fromkeys((*WHO, "harder_by", "interval"))}
    values: Dict[str, List[float]] = {}
    for who, rows, of in (("suite", on_suite, ""), ("control", on_control, "control_")):
        cases = classes.per_case(rows, measure)
        kept = {key: case["value"] for key, case in cases.items() if key not in leave_out}
        values[who] = drives = classes.per_drive(cases, kept)
        out.update({who: sum(drives) / len(drives) if drives else None, f"{of}drives": len(drives), f"{of}cases": len(kept),
                    f"{of}left_out": len(cases) - len(kept)})
    if not all(values.values()):
        return {**out, "verdict": "inconclusive", "why": "there is no case that could be judged in the " + " and in the ".join(
            who for who in WHO if not values[who])}
    ends = between(values["suite"], values["control"], critical)
    low, high = ends if measure == "failed" else (-ends[1], -ends[0])       # a lower score is worse
    by = (out["suite"] - out["control"]) * (1.0 if measure == "failed" else -1.0)
    out.update(harder_by=by, interval=[low, high])
    few = min(out["drives"], out["control_drives"])
    if few < FEWEST_OF_TWO:
        return {**out, "verdict": "inconclusive", "why": f"{few} drives are too few: an answer takes {FEWEST_OF_TWO} in each of the two suites"}
    if low > 0:
        small = f" and at most {points(high)}, and up to {points(margin)} were to count as equally hard" if high <= margin else ""
        return {**out, "verdict": "harder", "why": f"it is harder, by at least {points(low)}{small}"}
    if high <= margin:
        return {**out, "verdict": "not harder", "why": f"it is easier, by at least {points(-high)}" if high < 0 else
                f"it is at most {points(high)} harder, and up to {points(margin)} count as equally hard"}
    # With so many times the drives, one end of the interval gets past zero or below the margin if the difference stays as it is
    times = min((reach / room) ** 2 for reach, room in ((by - low, by), (high - by, margin - by)) if room > 0)
    return {**out, "verdict": "inconclusive", "why": f"it could be {points(high)} harder" + (f" or {points(-low)} easier" if low < 0 else "") +
            f". If the difference stays as it is, about {times:.1f} times as many drives in both suites are enough for an answer"}


def by_class(suite: dict, on_suite: Sequence[dict], on_control: Sequence[dict], measure: str, margin: float,
             leave_out: FrozenSet[str] = frozenset()) -> List[dict]:
    """Each class of clips in the suite against the whole control, beginning with the whole suite. `says` is what can be told of a class:
    "harder", "easier", "within the margin", or that it has "too few drives" to tell."""
    out, enough = [], None
    for part in classes.split(suite):
        found = compare(classes.rows_in(part, on_suite), on_control, measure, margin, leave_out, part["critical"])
        if enough is None:                  # the first part is the whole suite
            enough = min(found["drives"], found["control_drives"]) >= FEWEST_OF_TWO
        low, high = found["interval"] or (None, None)
        says = "too few drives" if not enough or found["drives"] < FEWEST_IN_CLASS else (
            "harder" if low > 0 else "easier" if high < 0 else "within the margin" if high <= margin else "too few drives")
        out.append({**{k: part[k] for k in ("aspect", "class", "position")}, "says": says,
                    **{k: found[k] for k in ("drives", "cases", *WHO, "harder_by", "interval")}})
    return out


def scenes(both: Dict[str, dict], rows: Dict[str, Sequence[dict]], leave_out: FrozenSet[str] = frozenset()) -> List[dict]:
    """The cases that were compared, with what was known about the clip, and how it ended under the key of its suite: `suite` or `control`.
    `fails` is this key if any seed failed, else "neither". Failures in the suite come first, then those in the control."""
    out = []
    for who in WHO:
        ended = registered.endings(rows[who])
        for case in both[who]["cases"]:
            key, about = case["episode_id"], both[who]["clips"][case["clip_id"]]
            if key in ended and key not in leave_out:
                out.append({"episode_id": key, "clip_id": case["clip_id"], "drive_id": about["drive"], "takeover_us": case.get("takeover_us"),
                            "fails": who if ended[key]["failed"] else "neither", **{k: about.get(k) for k in classes.ASPECTS},
                            "classes": classes.of_clip(about), who: ended[key]})
    return sorted(out, key=lambda scene: (*WHO, "neither").index(scene["fails"]))


# ── a comparison from its file to its verdict ────────────────────────────────────────────

FORM = {"name": (str, registry.NEEDED), "question": (registry.TEXT, None), "policy": (str, registry.NEEDED), "suite": (str, registry.NEEDED),
        "control": (str, registry.NEEDED), "measure": (tuple(MEASURES), "failed"), "margin": (registry.NUMBER, registry.NEEDED), "seeds": (int, 1)}


def names() -> List[str]:
    return registered.names(COMPARISONS)


def _about(both: Dict[str, dict]) -> List[str]:
    """What a reader has to know about the two suites themselves."""
    out, drives = [], [{clip["drive"] for clip in suite["clips"].values()} for suite in both.values()]
    if both["suite"]["level"] == "open_loop":
        out.append("this is about plans that nobody has carried out. A suite that is harder to plan for need not be harder to drive")
    out += sorted({suite["note"] for suite in both.values() if suite.get("note")})
    if drives[0] & drives[1]:
        out.append(f"{len(drives[0] & drives[1])} drives have clips in both suites. They are taken for different ones, which makes the interval "
                   "rather too wide than too narrow")
    known = {suite["name"]: [case["peak_us"] is not None for case in suite["cases"] if "peak_us" in case] for suite in both.values()}
    if not all(map(all, known.values())):
        out.append("the policy takes over before the heaviest traffic in " + " and in ".join(
            f"{sum(moments):,} of {len(moments):,} cases of {name}" for name, moments in known.items()) +
            f". For the others no such moment is known, and it takes over {both['suite']['takeover_s']:g} s into the clip")
    why = {clip["reason"] for suite in both.values() for clip in suite["left_out"]}
    if why:
        out.append("clips without a case: " + " and ".join(
            f"{len(suite['left_out']):,} of {len(suite['left_out']) + len(suite['clips']):,} for {suite['name']}" +
            (f" ({suites.left_out(suite)})" if suite["left_out"] else "") for suite in both.values()) + (
            ". Quiet clips can drop out in this way, and a suite that has lost them tends to be harder than the clips it stands for" if why & UNSEEN else ""))
    return out


def _from(suite: dict) -> str:
    """Where its clips come from, if it says so."""
    known = [suite.get("chosen"), suite.get("release") and f"release {suite['release']}"]
    return f" ({', '.join(filter(None, known))})" if any(known) else ""


def load(name: str) -> dict:
    """The terms of a comparison, checked: from comparisons/<name>.yaml, or from this file."""
    terms, path = registered.read(name, COMPARISONS, FORM, "comparison")
    registered.check_margin(path, terms["measure"], terms["margin"])
    try:
        both = [suites.load(terms[who]) for who in WHO]
    except suites.SuiteError as error:
        raise registered.TermsError(f"{error}. {path} may say how it is built") from error
    if both[0]["name"] == both[1]["name"]:
        raise registered.TermsError(f"{path}: {both[0]['name']} is compared with itself" if both[0]["sha256"] == both[1]["sha256"] else
                                    f"{path}: both suites are called {both[0]['name']}, and nobody could tell them apart")
    other = [f"{k} is {both[0].get(k)} in {terms['suite']} and {both[1].get(k)} in {terms['control']}" for k in ALIKE if both[0].get(k) != both[1].get(k)]
    if other:
        raise registered.TermsError(f"{path}: the two suites have to be alike in everything but their clips, and {'; '.join(other)}")
    for suite in both:
        run_suite.suited(suite, registry.policy(terms["policy"]))
    return {**terms, "suite_sha256": both[0]["sha256"], "control_sha256": both[1]["sha256"], "critical": CRITICAL}


def decide(terms: dict, *, runs: str = run_suite.RUNS, policy: Optional[dict] = None, say=print, **places) -> dict:
    """Run what is missing, compare, and return what is written to runs/comparisons/<name>/verdict.json. `policy` says where the policy
    runs (policy_python, policy_at), `places` where everything else does."""
    folder = os.path.join(runs, "comparisons", terms["name"])
    asked = registered.register(terms, folder, "comparison")
    both, name = {who: suites.load(terms[who]) for who in WHO}, terms["policy"]
    called = {who: suite["name"] for who, suite in both.items()}            # in the terms it may be a file
    out = {"comparison": terms["name"], "sha256": asked["sha256"], "registered_at": asked["at"], "verdict": "stopped", "why": None,
           "policy": name, "seeds": terms["seeds"], "level": both["suite"]["level"], **called,
           "suite_sha256": terms["suite_sha256"], "control_sha256": terms["control_sha256"],
           "releases": {who: suite.get("release") for who, suite in both.items()}, "runs": {}, "result": None, "classes": [], "scenes": [],
           "remarks": _about(both), "earlier": [], "finished_at": None}

    undrivable: Dict[str, str] = {}

    def drive(role: str, name: str, suite: dict, **where) -> dict:
        return registered.run(out, "comparison", role, name, suite, undrivable, seeds=terms["seeds"], runs=runs, **{**places, **where})

    try:
        unfit: FrozenSet[str] = frozenset()
        for who, suite in both.items():
            unfit |= registered.unfit(drive(f"recorded_{who}", RECORDED, suite), suite, say, f" of {called[who]}")
        done = {who: drive(who, name, suite, **(policy or {})) for who, suite in both.items()}
        early = [called[who] for who in WHO if done[who]["started"][0]["at"] < asked["at"]]
        if early:
            out["remarks"].append(f"{name} had already run on {' and '.join(early)} when these terms were registered, so they may have been "
                                  "chosen with its results in view")
        if done["suite"]["adapted"]:
            out["remarks"].append(f"{name} runs adapted: {', '.join(done['suite']['adapted'])}")
        gone = [f"{done[who]['withdrawn']:,} of {len(both[who]['cases']):,} cases of {called[who]}" for who in WHO if done[who]["withdrawn"]]
        if gone:
            out["remarks"].append(f"not compared: {' and '.join(gone)}, whose clips have been withdrawn from the dataset")
        rows = {who: done[who]["rows"] for who in WHO}
        result = compare(rows["suite"], rows["control"], terms["measure"], terms["margin"], unfit)
        for who, of in (("suite", ""), ("control", "control_")):
            say(f"  {who:<16}  {called[who]}{_from(both[who])}: " + (
                f"{name} {value(result[who], result['measure'])} in {result[of + 'drives']:,} drives, {result[of + 'cases']:,} cases"
                if result[of + "cases"] else "no case that could be judged"))
        out.update(result=result, verdict=result["verdict"], why=result["why"], scenes=scenes(both, rows, unfit),
                   classes=by_class(both["suite"], rows["suite"], rows["control"], terms["measure"], terms["margin"], unfit))
    except registered.Stop as stop:
        out["why"] = str(stop)
    return registered.remember(out, folder, out["runs"]["suite"] if out["result"] else None,
                               f"this comparison was made with {{}} other version(s) of {name} before. With every further one it becomes more "
                               "likely that two suites which are equally hard look different by luck")


def report(done: dict):
    result = done["result"]
    if result and result["interval"]:
        wide = max(len(done["policy"]), 6)

        def cells(part):
            if not part["cases"]:
                return f"{0:6d}"
            low, high = part["interval"]
            return (f"{part['drives']:6d}  {value(part['suite'], result['measure']):>{wide}}  {signed(part['harder_by']):>6} "
                    f"{f'({signed(low)} to {signed(high)})':<18}  {part['says']}")

        low, high = result["interval"]
        print(f"  measured          {MEASURES[result['measure']]}\n"
              f"  difference        {signed(result['harder_by'])} points (above zero is harder), 95% interval {signed(low)} to {signed(high)}, "
              f"margin {signed(result['margin'])}")
        lines = classes.lines(done["classes"], cells)
        if lines:
            print(f"{'':18}{'drives':>6}  {done['policy']:>{wide}}  difference to the whole control (interval)\n" + "\n".join(lines))
    for remark in done["remarks"]:
        print(f"  note              {remark}")
    print(f"\n{done['verdict'].upper()}: {done['suite']} against {done['control']} for {done['policy']}: {done['why']}\n"
          f"{os.path.join(done['folder'], 'verdict.json')}")


def main(arguments: Optional[Sequence[str]] = None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("comparison", help="its name in comparisons/, or a file")
    ap.add_argument("--expect", choices=sorted(EXIT), help="exit with 0 if this is the verdict, and with 1 if it is another")
    run_suite.add_places(ap)
    a = ap.parse_args(arguments)
    try:
        terms = load(a.comparison)
        print(f"{terms['name']}: is {terms['suite']} harder than {terms['control']} for {terms['policy']}?", flush=True)
        done = decide(terms, say=lambda text: print(text, flush=True), policy={"policy_python": a.policy_python, "policy_at": a.policy_at},
                      **run_suite.places(a, policy=False))
    except (registered.TermsError, RuntimeError, suites.SuiteError, registry.SheetError) as error:
        print(error, file=sys.stderr)
        sys.exit(2)
    report(done)
    try:
        print(scorecard.write(done["folder"], a.runs))
    except Exception as error:              # the verdict stands without it
        print(f"there is no scorecard: {type(error).__name__}: {error}", file=sys.stderr)
    sys.exit(EXIT[done["verdict"]] if a.expect is None else int(done["verdict"] != a.expect))


if __name__ == "__main__":
    main()
