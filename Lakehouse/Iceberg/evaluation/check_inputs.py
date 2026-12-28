#!/usr/bin/env python3
"""The input check: do the dataset's adapter and the driving policy mean the same by what they exchange?

    python check_inputs.py --dataset synthetic                      # the adapter, with all of its sensors
    python check_inputs.py --dataset synthetic --policy route_idm   # and the policy, with the cameras of this dataset

A wrong frame, unit or clock raises no error, it only makes scores worse. So nothing is scored before both sides have
passed: run_suite.py, and gate.py and compare_suites.py with it, looks for the two results or makes them, for the clips
of the suite and the sensors that the policy uses. check_dataset.py and check_policy.py say what is asked. An answer is
one of

  passed          it is as scenario.py promises, and the data could have shown the usual mistakes
  failed          it is not, with the mistake that would explain it, if there is one. Nothing is scored
  not measured    the material cannot tell. The run says so in its remarks
  does not apply  the sheet does not promise it

What fails and is right all the same is named in the sheet under `waived`, with the reason. That goes into the remarks
of every run. A waiver for `input` is one for all questions that begin with this word.

A result has a folder in ../user_data/runs/checks (EVAL_CHECKS), named after what was tested and a hash of all that can
change the answers: check.json, images with the boxes drawn in them, for a person to look at, and policy.log with what the
policy itself has said, errors included. The images are of the dataset, so its licence holds for them. A result is used
again until the hash changes, unless something in it has failed or a package was missing. `--again` makes it anew.

The exit code is 0 if nothing has failed, and 1 otherwise.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import sys
import tempfile
from typing import Collection, Dict, Iterable, List, Optional, Sequence, Tuple

import check_dataset
import check_policy
import findings
import provenance
import registry
from findings import covers
from policies import NoPlan
from synthetic import CAR

HERE = os.path.dirname(os.path.abspath(__file__))
# What decides the answers, beside the code that every run depends on (provenance.SCORING_CODE)
ASKS = {"dataset": ("check_dataset.py", "check_images.py", "drive.py", "findings.py"), "policy": ("check_policy.py", "findings.py")}
LOG = "policy.log"


class CheckError(RuntimeError):
    """What was tested has failed, or could not be tested."""


# ── the results ──────────────────────────────────────────────────────────────────────────

def _kept(runs: str, kind: str, sheet: dict, identity: dict, again: bool, ask) -> dict:
    """The stored result of this test, or what `ask(folder)` answers, which is stored then."""
    name, identity = sheet["name"], {**identity, "waived": sorted(sheet["waived"]),
                                     "asks": provenance.tree_hash(os.path.join(HERE, f) for f in ASKS[kind])}
    folder = os.path.join(os.environ.get("EVAL_CHECKS") or os.path.join(runs, "checks"), f"{kind}--{name}--{provenance.text_hash(identity)[:10]}")
    path = os.path.join(folder, "check.json")
    if os.path.exists(path) and not again:
        with open(path, encoding="utf-8") as fh:
            before = json.load(fh)
        # What has failed may have been repaired where no hash sees it, and a package that was missing may be there now.
        lacking = any(f["check"] == "sensors" and f["answer"] == findings.NOT_MEASURED for f in before["findings"])
        if not lacking and not judged(before, sheet)[0]:
            return {**before, "folder": folder}
    print(f"[check] the input check of {name}, which is repeated only when something has changed", flush=True)
    os.makedirs(folder, exist_ok=True)
    result = {"kind": kind, "name": name, **ask(folder), "made_at": provenance.now(), "machine": provenance.machine()["machine"], "identity": identity}
    with open(f"{path}.{os.getpid()}", "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=1)
        fh.write("\n")
    os.replace(f"{path}.{os.getpid()}", path)
    return {**result, "folder": folder}


def dataset(adapter, sheet: dict, *, runs: str, clips: Optional[Iterable[str]] = None, n: int = check_dataset.CLIPS,
            sensors: Optional[Collection[str]] = None, again: bool = False) -> dict:
    """The result for an adapter, as in check.json, with its `folder`. `clips` and `sensors`: as in check_dataset.check. If
    `clips` is a dict, it has a hash of what is in each clip, or None. Nobody has one of the images and clouds, so `again`
    is needed when only these are other ones than before."""
    named = check_dataset.chosen(adapter.list_clips() if clips is None else clips, n)
    files = {getattr(sys.modules.get(c.__module__), "__file__", None) for c in type(adapter).__mro__} - {None}
    identity = {"sheet": {k: sheet[k] for k in ("images", "cameras", "lidar", "tracks", "route", "road_edges")}, "n": n,
                "clips": {clip: clips[clip] for clip in named} if isinstance(clips, dict) else named,
                "sensors": None if sensors is None else sorted(sensors), "adapter": provenance.tree_hash(files),
                "code": provenance.code()["code_sha256"]}
    return _kept(runs, "dataset", sheet, identity, again, lambda folder: check_dataset.check(adapter, sheet, named, n, sensors, folder))


def policy(asker, sheet: dict, asked: dict, about: dict, cameras: Dict[str, tuple], car: Optional[str], *, runs: str,
           again: bool = False, log: Optional[str] = None) -> dict:
    """The result for a policy. `asker` answers for it (run_suite._policy), and `about` is what it says of itself. `cameras`
    are what it sees through (check_policy.cameras_of), and `car` is what the dataset calls a car. The folder gets a copy of
    `log`, the file its server writes."""
    car = car or CAR[2]
    weights, examples = about.get("weights") or {}, os.path.join(check_policy.SAMPLES, sheet["name"])
    identity = {"policy": registry.fingerprint(sheet), "seeded": sheet["seeded"], "learned": bool(sheet["trained_on"]), "asked": asked,
                "weights": weights.get("sha256") or weights.get("problem"), "code": [provenance.code()["code_sha256"], about.get("code_sha256")],
                "cameras": {name: [dataclasses.asdict(camera), hz] for name, (camera, hz) in cameras.items()}, "car": car, "examples": provenance.tree_hash([examples]) if os.path.isdir(examples) else None,
                "machine": about.get("machine")}

    def ask(folder):
        try:
            return check_policy.check(asker, sheet, asked, cameras=cameras, car=car)
        except NoPlan as error:                             # the server is gone, or the scenes could not be sent
            raise CheckError(f"the input check of {sheet['name']} came to no end: {error}") from error
        finally:
            if log and os.path.exists(log):
                shutil.copyfile(log, os.path.join(folder, LOG))
    return _kept(runs, "policy", sheet, identity, again, ask)


# ── what follows from them ───────────────────────────────────────────────────────────────

def judged(result: dict, sheet: dict) -> Tuple[List[str], List[str]]:
    """(what has failed and is not waived, what to keep in mind)"""
    waived, said = sheet["waived"], result["findings"]
    wrong = findings.failed(said)
    problems = [f"{f['check']}: {f['text']}" for f in wrong if not any(covers(w, f["check"]) for w in waived)]
    remarks = []
    for waiver, reason in waived.items():
        if any(covers(waiver, f["check"]) for f in wrong):
            remarks.append(f"{waiver!r} fails and is waived: {reason}")
        elif any(covers(waiver, f["check"]) for f in said):
            remarks.append(f"{waiver!r} is waived and does not fail any more")
    unknown = [f["check"] for f in said if f["answer"] == findings.NOT_MEASURED]
    if unknown:
        remarks.append(f"could not tell: {', '.join(unknown)}")
    return problems, remarks


def insist(result: dict, sheet: dict) -> dict:
    """What a run keeps of a result, with the `remarks` for whoever reads its scores. CheckError if something has failed that is
    not waived."""
    problems, remarks = judged(result, sheet)
    if problems:
        listed = "\n".join(f"  {p}" for p in problems)
        where = "its adapter" if result["kind"] == "dataset" else "the code that hands its input over"
        log = os.path.join(result["folder"], LOG)
        raise CheckError(f"{result['name']} has not passed the input check, so nothing is scored:\n{listed}\nRepair {where}. If it is right as it "
                         f"is, say why in its sheet, under `waived`.\nAll answers: {os.path.join(result['folder'], 'check.json')}" +
                         (f"\nWhat it said itself: {log}" if os.path.exists(log) else ""))
    about = "input check of the dataset" if result["kind"] == "dataset" else "input check"
    return {"check": os.path.basename(result["folder"]), "made_at": result["made_at"], "answers": {f["check"]: f["answer"] for f in result["findings"]},
            **({"measured": result["measured"]} if result.get("measured") else {}), "remarks": [f"{about}: {remark}" for remark in remarks]}


# ── the command ──────────────────────────────────────────────────────────────────────────

def report(result: dict, sheet: dict) -> bool:
    """Print it. Whether nothing stands in the way."""
    problems, remarks = judged(result, sheet)
    print(f"\n{result['name']} ({result['kind']})\n{findings.lines(result['findings'])}")
    m = result.get("measured")
    if m:
        most = ", ".join(f"{k.split('_')[0].upper()} {v:g} GB" for k, v in (m["memory"] or {}).items() if k.endswith("_gb"))
        print(f"  {m['plans']} plans, {m['plan_s']:.3g} s each and {m['longest_plan_s']:.3g} s at most; most memory: {most}")
    for remark in remarks:
        print(f"  note: {remark}")
    print(f"  {'NOT PASSED' if problems else 'passed'}; {result['folder']}")
    return not problems


def main(arguments: Optional[Sequence[str]] = None):
    import run_suite
    from adapters import ADAPTERS, get_adapter

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", required=True, help="name of its sheet in registry/datasets/")
    ap.add_argument("--policy", help="names of sheets in registry/policies/, with commas between them")
    ap.add_argument("--clips", help="look at these, with commas between them, and not at some from all over the dataset")
    ap.add_argument("--n", type=int, help=f"look at so many clips ({check_dataset.CLIPS})")
    ap.add_argument("--closed-loop", action="store_true", help="ask the policy for plans as in closed loop (sheet)")
    ap.add_argument("--again", action="store_true", help="make results anew that are there already")
    ap.add_argument("--policy-python", help="the interpreter that has the policy's libraries")
    ap.add_argument("--policy-at", help="host:port of a policy server that runs already")
    ap.add_argument("--runs", default=run_suite.RUNS, help="the folder of all runs (%(default)s)")
    a = ap.parse_args(arguments)
    try:
        data, clips = registry.dataset(a.dataset), a.clips.split(",") if a.clips else None
        wanted = [registry.policy(name) for name in a.policy.split(",")] if a.policy else []
        if len(wanted) > 1 and (a.policy_python or a.policy_at):
            raise CheckError("--policy-python and --policy-at are about one policy: give one")
        if a.dataset not in ADAPTERS:
            raise CheckError(f"{a.dataset} has a sheet, but no adapter of this name is in adapters.ADAPTERS")
        result = dataset(get_adapter(a.dataset), data, runs=a.runs, clips=clips, n=a.n or (len(clips) if clips else check_dataset.CLIPS), again=a.again)
        fine = [report(result, data)]
        for sheet in wanted:
            level = "closed_loop_tracks" if a.closed_loop and not sheet["needs"]["cameras"] else "open_loop"
            found = registry.match(sheet, data, level)
            if found["answer"] == registry.CANNOT:
                raise CheckError(f"{sheet['name']} cannot run on {data['name']}: {'; '.join(found['reasons'])}")
            asked = dict(sheet["closed_loop"]) if a.closed_loop else run_suite.plan_length({"level": level, "horizon_s": float("inf")}, sheet)
            with tempfile.TemporaryDirectory(prefix="input-check-") as made:
                log = os.path.join(made, LOG)
                with run_suite._policy(sheet, level, asked, python=a.policy_python, at=a.policy_at, log=log) as (asker, _, about):
                    fine.append(report(policy(asker, sheet, asked, about, check_policy.cameras_of(sheet, data, found["converted"]),
                                              result["car"], runs=a.runs, again=a.again, log=log), sheet))
    except (RuntimeError, registry.SheetError) as error:
        sys.exit(f"\n{error}")
    sys.exit(0 if all(fine) else 1)


if __name__ == "__main__":
    main()
