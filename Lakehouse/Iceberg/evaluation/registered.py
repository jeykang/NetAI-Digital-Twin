"""What a gate (gate.py) and a comparison of two suites (compare_suites.py) share. The search for failures (failures.py) runs policies in the
same way, but it asks no question of this kind and has no terms.

Each is a file with a question and its terms: everything that the answer depends on. The terms are registered before anything runs
and cannot be changed afterwards (register); other terms are another question. The recorded driver goes first (unfit), then whatever
has not run yet (run), and the verdict keeps those from before (remember)."""
from __future__ import annotations

import json
import os
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple

import provenance
import registry
import run_suite
import suites

RECORDED, RECORDED_MAY_FAIL = "replay_human", 0.05
MEASURES = {"failed": "share of failed cases", "score": "score"}
LARGEST_MARGIN = 0.20


class TermsError(ValueError):
    """A question is not described as it has to be, or it was registered with other terms."""


class Stop(Exception):
    """Why a question cannot be answered."""


# ── the terms ────────────────────────────────────────────────────────────────────────────

def names(folder: str) -> List[str]:
    return sorted(f[:-len(".yaml")] for f in os.listdir(folder) if f.endswith(".yaml"))


def read(name: str, folder: str, form: dict, what: str) -> Tuple[dict, str]:
    """(terms, path) of the question <folder>/<name>.yaml, or of this file. `what` says which kind it is: a gate or a comparison."""
    import yaml

    path = name if name.endswith(".yaml") else os.path.join(folder, f"{name}.yaml")
    if not os.path.exists(path):
        raise TermsError(f"there is no {what} {name!r}, only {names(folder)}")
    with open(path, encoding="utf-8") as fh:
        try:
            terms = registry._filled(yaml.safe_load(fh), form, path)
        except registry.SheetError as error:
            raise TermsError(str(error)) from error
    if terms["name"] != os.path.basename(path)[:-len(".yaml")]:
        raise TermsError(f"{path} is about the {what} {terms['name']!r}")
    if terms["seeds"] < 1:
        raise TermsError(f"{path}: {terms['seeds']} seeds")
    return terms, path


def check_margin(path: str, measure: str, margin: Optional[float]):
    if margin is None or not 0 < margin <= LARGEST_MARGIN:
        raise TermsError(f"{path}: the margin for {measure!r} is {margin}, and has to be above 0 and at most {LARGEST_MARGIN}")


def register(terms: dict, folder: str, what: str) -> dict:
    """Write down the terms before anything runs, or make sure that they are still the same."""
    path = os.path.join(folder, "registered.json")
    digest = provenance.text_hash({k: v for k, v in terms.items() if k != "question"})
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            before = json.load(fh)
        if before["sha256"] != digest:
            other = sorted(k for k in {*terms, *before[what]} - {"question"} if terms.get(k) != before[what].get(k))
            raise TermsError(f"the {what} {terms['name']!r} was registered on {before['at']} with other terms ({', '.join(other)}). "
                             "Give it another name to ask another question")
        return before
    os.makedirs(folder, exist_ok=True)
    registered = {what: terms, "sha256": digest, "at": provenance.now(), "commit": provenance.commit()}
    run_suite.write_json(path, registered)
    return registered


def fair(suite: dict, policy: str, path: str):
    """No question is about a suite that only finds failures (TermsError), a policy that cannot run on the suite (RunError), or one that
    was trained on some of it (TermsError)."""
    if suites.for_discovery(suite):
        raise TermsError(f"{path}: {suite['name']} is for finding failures, and what is found there is trained on. No verdict can rest on it: "
                         "suites.py can build one that judges policies")
    known = run_suite.suited(suite, registry.policy(policy))["known"]
    if known:
        raise TermsError(f"{path}: {policy} was {known}. So nobody could say whether it drives well or remembers. suites.py can build a "
                         "suite without these drives (--without)")


# ── the runs ─────────────────────────────────────────────────────────────────────────────

def run(out: dict, what: str, role: str, policy: str, suite: dict, undrivable: Dict[str, str], **how) -> dict:
    """run_suite.run. The verdict `out` gets to know which run this is and what it says about itself. `undrivable` gets to know what the
    simulator cannot finish with the recorded driver, and nobody else drives that."""
    done = run_suite.run(suite, policy, undrivable=undrivable, **how)
    out["runs"][role] = done["run_id"]
    never = {row["episode_id"]: row["detail"] for row in done["rows"] if row["reason"] == "undrivable"}
    undrivable.update(never)
    of = f"{suite['name']}: " if what == "comparison" else ""       # which of its two suites a remark is about
    remarks = [*(f"{policy}: {x}" for x in done["remarks"]), *(of + x for x in done["checks"]["dataset"]["remarks"])]
    if never:
        remarks.append(f"{of}the simulator cannot finish {len(never):,} of {len(suite['cases']):,} cases, not even with the recorded driver, and "
                       f"nobody is judged by them. It says of the first one: {next(iter(never.values()))}")
    out["remarks"] += [r for r in remarks if r not in out["remarks"]]
    if not done["complete"]:
        raise Stop(f"the run of {policy} on {suite['name']} is incomplete ({done['missing']}). Start the {what} again "
                   "to repeat what is missing. If a case never gets through, its clip has to be left out, in another suite")
    return done


def unfit(recorded: dict, suite: dict, say, of: str = "") -> FrozenSet[str]:
    """The cases by which no policy is judged: even the recorded driver fails in them, or the simulator cannot finish them even with it.
    With many of them, the evaluation is at fault."""
    failed, never = (frozenset(row["episode_id"] for row in recorded["rows"] if of_those(row)) for of_those in (
        lambda row: row["failed"], lambda row: row["reason"] == "undrivable"))
    n, found = len(suite["cases"]), failed | never
    said = f"fails in {len(failed)} of {n} cases{of}" + (f", and the simulator cannot finish {len(never)}" if never else "")
    say(f"  recorded driver   {said}" + (", which are left out" if found else ""))
    if len(found) > RECORDED_MAY_FAIL * n:
        raise Stop(f"the recorded driver {said}: something is wrong with the suite or with the simulation, and no policy can be judged by it")
    return found


def endings(rows: Sequence[dict]) -> Dict[str, dict]:
    """episode_id -> how it ended: the share of the seeds that failed, the mean score, and from a seed that failed, if one did, what
    happened, after how many seconds, and with whom."""
    cases: Dict[str, list] = {}
    for row in rows:
        if row["failed"] is not None:
            cases.setdefault(row["episode_id"], []).append(row)

    def ending(rows):
        shown = next((row for row in rows if row["failed"]), rows[0])
        planned = "t0_us" in shown          # in open loop: only the plan is looked at, and nothing is wrong with it but whom it hits
        begins, ends = ("t0_us", "collision_t_us") if planned else ("takeover_us", "end_us")
        what = ("collision" if shown["collision_track"] else shown["reason"]) if planned else shown["outcome"]
        return {**{k: sum(row[k] for row in rows) / len(rows) for k in ("failed", "score")}, "seed": shown["seed"],
                "outcome": what, "partner": shown["collision_track"],
                "after_s": (shown[ends] - shown[begins]) / 1e6 if shown["failed"] and shown[ends] is not None else None}
    return {key: ending(rows) for key, rows in cases.items()}


# ── the verdict ──────────────────────────────────────────────────────────────────────────

def remember(out: dict, folder: str, tried: Optional[str], remark: str) -> dict:
    """Write the verdict to <folder>/verdict.json, and keep those about other versions that were there before. `tried` is the run that
    has been judged, None if none has. `remark` is what a reader has to know if there are others, with their number as {}."""
    path = os.path.join(folder, "verdict.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            before = json.load(fh)
        out["earlier"] = before["earlier"]
        if before["tried"] and before["tried"] != tried:
            out["earlier"] = [*before["earlier"], {k: v for k, v in before.items() if k != "earlier"}]
    out.update(tried=tried, finished_at=provenance.now())
    if out["earlier"]:
        out["remarks"].append(remark.format(len(out["earlier"])))
    run_suite.write_json(path, out)
    return {**out, "folder": folder}


def points(share: float) -> str:
    return f"{100 * share:.1f} points"


def signed(share: float) -> str:
    return f"{100 * share:+.1f}"


def value(share: float, measure: str) -> str:
    return f"{100 * share:.1f}%" if measure == "failed" else f"{share:.3f}"
