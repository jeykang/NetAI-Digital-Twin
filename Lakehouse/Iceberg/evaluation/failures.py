#!/usr/bin/env python3
"""Finds the clips in which driving policies fail, so that the next Gold release can include them.

    python failures.py discovery --policy route_idm,vavam
    python failures.py synthetic-discovery --policy constant_velocity --root ../user_data/synthetic

The suite must be a discovery suite (suites.py build --discovery) because the clips found here will be trained on. If they came from a
suite that judges policies, that suite would soon test nothing but memory.

The recorded driver runs first, and then each policy runs on the whole suite (run_suite.py). As in a gate, a case says nothing about a
policy if the recorded driver also fails in it, or if the simulator cannot finish it even with the recorded driver. A case is also ignored
if the policy's own program ends it with an error or without a usable plan, since training on the clip would not fix that. A clip counts as
failed if the policy fails in one of its cases in at least half of the seeds.

The result is a signal of Gold like the others (planning/README.md), written to one file per suite and policy in the dataset folder:

    <folder>/.failures/<suite>--<policy>.parquet

The file has one row for each clip by which the policy could be judged. If it failed there (`failed`), the row also gives

    position    when it is this clip's turn to get a place in Gold, if there are more failures than places. The order is random but
                repeatable, and a drive's second clip comes after the first clip of every drive
    failed_us   when the policy failed, on the clock of the clip. `outcome` says how, `partner` with whom, and `seed` in which seed

The next time Gold is scored (nvidia_ingestion/run_gold_score.py), failures get places of their own in it, and the release marks which clips
entered this way (release_gold.py).

Each file records the policy's latest run on that suite. Running a new version of the policy overwrites the file unless its sheet has a
different name. Deleting the file keeps its failures out of the next Gold."""
from __future__ import annotations

import argparse
import collections
import os
import sys
from typing import Dict, FrozenSet, List, Optional, Sequence

import evaluator
import provenance
import registered
import registry
import run_suite
import suites
from registered import RECORDED

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from planning import signals  # noqa: E402

FOLDER = ".failures"
SHARE = 0.5             # of the seeds: so many have to fail
COLUMNS = {"clip_id": "string", "failed": "bool", "position": "int64", "policy": "string", "suite": "string", "suite_sha256": "string",
           "level": "string", "drive_id": "string", "episode_id": "string", "start_us": "int64", "share": "float64", "failed_us": "int64",
           "outcome": "string", "partner": "string", "seed": "int64", "run_id": "string", "fingerprint": "string", "weights": "string",
           "found_at": "string"}
ONLY_PLANS = ("in open loop nobody drives. Where the plans of a policy collide says little about where it fails when it drives (ALPASIM.md), "
              "so a closed-loop suite is the better one, if the policy can run on it")


def check(suite: dict, wanted: Sequence[str]):
    """RunError unless the suite is there to find failures and all policies can run on it."""
    if not suites.for_discovery(suite):
        raise run_suite.RunError(f"{suite['name']} is for judging policies, and what is found here is trained on. suites.py builds a suite for "
                                 "finding failures with --discovery")
    if RECORDED in wanted:
        raise run_suite.RunError(f"{RECORDED} is the recorded driver: a case in which it fails says nothing about anybody")
    for policy in wanted:
        run_suite.suited(suite, registry.policy(policy))


def _ended_itself(row: dict) -> bool:
    """The policy's program had an error or gave no usable plan."""
    return row["reason"] in evaluator.POLICY_FAULTS or row.get("outcome") == "policy-fault"


def by_clip(suite: dict, rows: Sequence[dict], leave_out: FrozenSet[str] = frozenset()) -> Dict[str, dict]:
    """How a policy fared, from the rows of its run (run_suite.run): clip_id -> its first failed case, or its first case if none failed, with
    how that case ended (registered.endings) and the `share` of seeds that failed. Clips by which it cannot be judged are left out."""
    ended = registered.endings([row for row in rows if row["episode_id"] not in leave_out and not _ended_itself(row)])
    clips: Dict[str, List[dict]] = {}
    for case in suite["cases"]:
        if case["episode_id"] in ended:
            end = ended[case["episode_id"]]
            clips.setdefault(case["clip_id"], []).append({**case, **end, "share": end["failed"], "failed": end["failed"] >= SHARE})
    return {clip_id: next((case for case in cases if case["failed"]), cases[0]) for clip_id, cases in clips.items()}


def signal(adapter, suite: dict, run: dict, clips: Dict[str, dict]) -> List[dict]:
    """The rows of a policy's file, from by_clip()."""
    begins = "t0_us" if suite["level"] == "open_loop" else "takeover_us"
    turns = {clip_id: n for n, clip_id in enumerate(suites._at_random(adapter, [k for k, case in clips.items() if case["failed"]]))}
    of_run = {**{k: run[k] for k in ("policy", "suite", "suite_sha256", "level", "run_id", "fingerprint")},
              "weights": run["weights"].get("sha256"), "found_at": provenance.now()}
    rows = []
    for clip_id, case in clips.items():
        row = {**of_run, "clip_id": clip_id, "drive_id": suite["clips"][clip_id]["drive"], "start_us": case[begins],
               **{k: case[k] for k in ("episode_id", "failed", "share")}}
        if case["failed"]:
            row.update({k: case[k] for k in ("outcome", "partner", "seed")}, position=turns[clip_id],
                       failed_us=None if case["after_s"] is None else case[begins] + round(case["after_s"] * 1e6))
        rows.append(row)
    return rows


def search(suite: dict, wanted: Sequence[str], adapter, *, policy: Optional[dict] = None, say=print, **how) -> dict:
    """Let these policies run on a discovery suite, and write what each of them fails in to the folder of the dataset (`adapter.root`).
    `policy` says where the policy runs (policy_python, policy_at), `how` where and how often everything does."""
    import pyarrow as pa

    check(suite, wanted)
    out = {"suite": suite["name"], "runs": {}, "files": {}, "failed": {}, "remarks": [ONLY_PLANS] if suite["level"] == "open_loop" else []}
    undrivable: Dict[str, str] = {}

    def drive(name: str, **where) -> dict:
        return registered.run(out, "search", name, name, suite, undrivable, **{**how, **where})

    leave_out = registered.unfit(drive(RECORDED), suite, say)
    for name in wanted:
        run = drive(name, **(policy or {}))
        clips, errors = by_clip(suite, run["rows"], leave_out), sum(map(_ended_itself, run["rows"]))
        if not clips:
            raise registered.Stop(f"there is no clip in {suite['name']} by which {name} could be judged")
        rows = signal(adapter, suite, run, clips)
        path = os.path.join(adapter.root, FOLDER, f"{suite['name']}--{name}.parquet")
        signals.write_rows(path, rows, pa.schema([(k, pa.type_for_alias(kind)) for k, kind in COLUMNS.items()]))
        ends = collections.Counter(row["outcome"] for row in rows if row["failed"])
        out["files"][name], out["failed"][name] = path, sum(ends.values())
        say(f"  {name:<16}  fails in {sum(ends.values()):,} of {len(clips):,} clips" + (
            f": {', '.join(f'{n:,} x {what}' for what, n in ends.most_common())}" if ends else "") + (
            f". Its own program ended {errors:,} case{'s, which count' if errors > 1 else ', which counts'} for nothing" if errors else "")
            + f"\n{'':20}wrote {path}")
    return out


def main(arguments: Optional[Sequence[str]] = None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("suite", help="a discovery suite: its name in suites/, or a file")
    ap.add_argument("--policy", required=True, help="names of sheets in registry/policies/, with commas between them")
    ap.add_argument("--seeds", type=int, default=1, help="how often each case is run (%(default)s). Policies that draw no numbers are run once")
    ap.add_argument("--root", default=os.environ.get("NFS_ROOT") or None, help="the dataset's folder, in which its signal files are kept "
                                                                               "(NFS_ROOT; without either, the one that the adapter knows)")
    run_suite.add_places(ap)
    a = ap.parse_args(arguments)
    try:
        suite, wanted = suites.load(a.suite), list(dict.fromkeys(filter(None, a.policy.split(","))))
        if len(wanted) > 1 and (a.policy_python or a.policy_at):
            raise run_suite.RunError("--policy-python and --policy-at are about one policy: give one")
        print(f"{suite['name']}: in which clips do these policies fail? {', '.join(wanted)}", flush=True)
        done = search(suite, wanted, signals.open_dataset(suite["dataset"], a.root), seeds=a.seeds, say=lambda text: print(text, flush=True),
                      policy={"policy_python": a.policy_python, "policy_at": a.policy_at}, **run_suite.places(a, policy=False))
    except (registered.Stop, RuntimeError, suites.SuiteError, registry.SheetError) as error:
        sys.exit(str(error))
    for remark in done["remarks"]:
        print(f"  note              {remark}")
    print("Gold takes them in when it is scored the next time (nvidia_ingestion/run_gold_score.py)")


if __name__ == "__main__":
    main()
