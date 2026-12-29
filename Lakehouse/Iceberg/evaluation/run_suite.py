#!/usr/bin/env python3
"""Runs driving policies on a suite, and keeps what it takes to judge, repeat or continue the run.

    python run_suite.py --suite synthetic-closed --policy constant_velocity,route_idm

Every run has a folder in ../user_data/runs/ (EVAL_RUNS):

    run.json        what was run, with which versions, on which machine, and how it went
    suite.json      the suite as it was
    rows.jsonl      a line per case, written as soon as the case is over
    cases.parquet   the same as a table, once the run is complete. nvidia_ingestion/land_runs.py lands it
    policy.log      what the policy said. A closed-loop run also keeps AlpaSim's logs and every drive

The folder is named after the suite, the policy and a hash of all that can change a score: the cases, the
policy's code, sheet and weights, horizon and seeds, and the versions of evaluator and simulator
(`identity` in run.json). So the same command finds the run again. It continues one that was stopped with
what is missing, and only reports one that is complete. After a change in any of these it starts another
run. To repeat a run from the start, delete its folder.

Nothing is scored before dataset and policy have passed the input check (check_inputs.py). Its answers are part of
run.json.

A case is over when it has a score, or when the policy itself has failed in it: an error or no usable plan
counts as failed, with the score 0, because leaving it out would reward it. A clip that the dataset has withdrawn is
left out. Whatever else keeps a case from being scored (`reason`) says nothing about the policy, and the case is tried
again: at once if there are few of them (A_FEW), else next time. Until then the run is incomplete and the exit code is 1.
A case that the simulator cannot finish with the recorded driver either is over as well. A gate or a comparison, which
lets the recorded driver go first, leaves it out for everybody.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import fcntl
import json
import multiprocessing
import os
import statistics
import subprocess
import sys
import time
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

import check_inputs
import check_policy
import classes
import closed_loop
import evaluator
import manifests
import policies
import provenance
import registry
import suites
from adapters import get_adapter
from policy_client import RemotePolicy, served
from scenario import derive_seed

HERE = os.path.dirname(os.path.abspath(__file__))
RUNS = os.environ.get("EVAL_RUNS") or os.path.join(os.path.dirname(HERE), "user_data", "runs")
HORIZON_S, STEP_S = 4.0, 0.5            # of a plan in open loop, unless the policy's is shorter
# So many errors of a policy without a single plan mean that it is not set up right.
ABORT_AFTER = 10
SCENES_AT_ONCE = 200                    # in closed loop. AlpaSim starts anew for every batch, which takes about 15 s
# If more than this share of the cases got no score, something is wrong that has to be mended first. Nothing is tried again at once then.
A_FEW = 0.05
FOR_GOOD = frozenset({"withdrawn", "undrivable"})       # why a case never gets a score

NUMBERS, POINTS = "float64", "list<list<float64>>"
COMMON = {"run_id": "string", "suite": "string", "dataset": "string", "level": "string", "policy": "string",
          "episode_id": "string", "clip_id": "string", "drive_id": "string", "situation": "string", "seed": "int64",
          "policy_seed": "int64", "status": "string", "reason": "string", "detail": "string", "failed": "bool",
          "score": NUMBERS}
OPEN = {"t0_us": "int64", "nc": NUMBERS, "ttc": NUMBERS, "ep": NUMBERS, "hc": NUMBERS, "ec": NUMBERS,
        "collision_t_us": "int64", "collision_track": "string", "plan": POINTS, "plan_s": NUMBERS, "covered": NUMBERS}
CLOSED = {"takeover_us": "int64", "outcome": "string", "fault": "string", "end_us": "int64", "ttc": NUMBERS,
          "ep": NUMBERS, "hc": NUMBERS, "ec": NUMBERS, "collision_track": "string", "dist_m": NUMBERS,
          "recorded_m": NUMBERS, "progress": NUMBERS, "max_gap_m": NUMBERS, "path": POINTS, "plans": "int64",
          "plan_s": NUMBERS, "scene_uuid": "string", "simulator_version": "string", "renderer_version": "string",
          "drive": "string", "log": "string"}


class RunError(RuntimeError):
    """This run cannot be made, or not here, or not now."""


def columns(level: str) -> Dict[str, str]:
    return {**COMMON, **(OPEN if level == "open_loop" else CLOSED), "machine": "string", "finished_at": "string"}


# ── what is asked of the policy ──────────────────────────────────────────────────────────

def plan_length(suite: dict, sheet: dict, horizon_s: Optional[float] = None, step_s: Optional[float] = None) -> dict:
    """{"horizon_s", "step_s"} of the plans in this run. In closed loop the policy's sheet says it."""
    if suite["level"] != "open_loop":
        return dict(sheet["closed_loop"])
    furthest = sheet["returns"]["horizon_s"]
    asked = {"horizon_s": float(horizon_s or min(HORIZON_S, furthest or HORIZON_S, suite["horizon_s"])),
             "step_s": float(step_s or STEP_S)}
    if asked["horizon_s"] > suite["horizon_s"] + 1e-9:
        raise RunError(f"{suite['name']} has room for plans of {suite['horizon_s']:g} s, not {asked['horizon_s']:g} s")
    problem = registry.cannot_plan(sheet, **asked)
    if problem:
        raise RunError(problem)
    return asked


def suited(suite: dict, sheet: dict) -> dict:
    """registry.match for this suite, and in `known` how much of it the policy was trained on (manifests.known). RunError when the
    policy cannot run on it."""
    data = registry.dataset(suite["dataset"])
    found = registry.match(sheet, data, suite["level"])
    if found["answer"] == registry.CANNOT:
        raise RunError(f"{sheet['name']} cannot run on {suite['name']}: {'; '.join(found['reasons'])}")
    history = closed_loop.settings(sheet, data)["warmup_s"]
    if history > suite["history_s"] + 1e-9:
        raise RunError(f"{sheet['name']} looks {history:g} s back, {suite['name']} only has {suite['history_s']:g} s")
    known = manifests.known(get_adapter(suite["dataset"]), suite, sheet) if sheet["manifests"].get(suite["dataset"]) else None
    return {**found, "known": known, "remarks": [*found["remarks"], *([f"{known}. How it does there says little about other clips"] if known else [])]}


def _alpasim_version(python: Optional[str]) -> str:
    python = python or os.environ.get("ALPASIM_PYTHON") or sys.executable
    try:
        return subprocess.run([python, os.path.join(HERE, "alpasim_drive.py"), "--version"], check=True,
                              capture_output=True, text=True, timeout=120).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise RunError(f"{python} has no AlpaSim, which a closed-loop suite needs. README.md, \"Closed loop\", says how "
                       "to install it; ALPASIM_PYTHON says where it is") from error


@contextlib.contextmanager
def _policy(sheet: dict, level: str, asked: dict, *, python: Optional[str], at: Optional[str], log: str) -> Iterator[tuple]:
    """(policy for the open-loop evaluator, address of its server, what it says about itself). A policy
    that the protocol cannot give what it needs runs in this process, which is only possible in open loop."""
    if level == "open_loop" and (sheet["needs"]["recording"] or sheet["needs"]["lidar"]):
        policy = policies.load(sheet["code"])
        yield policy, None, {"name": policy.name, "weights": provenance.weights(policy), **{
            k: v for k, v in provenance.machine().items() if k in ("machine", "python")}}
        return
    server = contextlib.nullcontext(at) if at else served(
        sheet["code"], python=python, log=log, horizon_s=asked["horizon_s"], dt_s=asked["step_s"])
    with server as address:
        policy = RemotePolicy(sheet["name"], address, registry.images(sheet))
        about = policy.about()
        if about["name"] != sheet["name"]:
            raise RunError(f"the server at {address} runs {about['name']}, not {sheet['name']}")
        yield policy, address, about


# ── the cases ────────────────────────────────────────────────────────────────────────────

class _Frozen:
    """The dataset as the suite knows it. Remembers when a clip is no longer what it was."""

    def __init__(self, adapter, suite: dict):
        self._adapter, self._suite, self.changed = adapter, suite, None

    def load(self, clip_id: str):
        sc = self._adapter.load(clip_id)
        if sc is not None and not sc.actors_missing:
            self.changed = self.changed or suites.changed(self._suite, sc)
        return sc

    def __getattr__(self, name):
        if name.startswith("__") or name == "_adapter":         # asked for while it is being unpickled
            raise AttributeError(name)
        return getattr(self._adapter, name)

    def check(self):
        if self.changed:
            raise suites.SuiteError(self.changed)


_W: dict = {}


def _set_up(suite: dict, policy, asked: dict):
    _W.update(adapter=_Frozen(get_adapter(suite["dataset"]), suite), policy=policy, asked=asked)


def _decide(task: Tuple[str, List[dict]]) -> List[dict]:
    """The rows of one clip in open loop."""
    clip_id, cases = task
    sc, reason, detail = evaluator.load_clip(_W["adapter"], clip_id)
    _W["adapter"].check()
    if sc is None:
        return [{**case, **evaluator.dropped_case(clip_id, case["t0_us"], reason, detail), "status": "dropped"} for case in cases]
    rows = []
    for case in cases:
        try:
            row = evaluator.score_decision(_W["policy"], sc, case["t0_us"], horizon_s=_W["asked"]["horizon_s"],
                                           dt_s=_W["asked"]["step_s"], seed=case["policy_seed"])
        except policies.NoPlan as error:                        # the server is gone
            raise RunError(str(error)) from error
        if row["status"] != "scored":
            evaluator.dropped_case(clip_id, case["t0_us"], row["reason"], row["detail"])
        rows.append({**row, **case})
    return rows


def _open_loop(suite: dict, policy, asked: dict, todo: List[dict], workers: int) -> Iterator[dict]:
    clips: Dict[str, List[dict]] = {}
    for case in todo:
        clips.setdefault(case["clip_id"], []).append(case)
    if workers <= 1:
        _set_up(suite, policy, asked)
        for task in clips.items():
            yield from _decide(task)
        return
    # Not by fork: a connection to a policy server does not survive it.
    with multiprocessing.get_context("spawn").Pool(workers, _set_up, (suite, policy, asked)) as pool:
        for rows in pool.imap_unordered(_decide, clips.items()):
            yield from rows


def _closed_loop(suite: dict, sheet: dict, address: str, todo: List[dict], folder: str, **how) -> Iterator[dict]:
    """Batch after batch, because the scenes of all cases in a call are written before the first of them is driven."""
    adapter, needs = _Frozen(get_adapter(suite["dataset"]), suite), closed_loop.settings(sheet, registry.dataset(suite["dataset"]))
    for first in range(0, len(todo), SCENES_AT_ONCE):
        cases = {(case["episode_id"], case["policy_seed"]): case for case in todo[first:first + SCENES_AT_ONCE]}
        if len(todo) > SCENES_AT_ONCE:
            print(f"[suite] writing the scenes of cases {first + 1} to {first + len(cases)}", flush=True)
        drives = closed_loop.drives(
            adapter, [{**{k: case[k] for k in ("episode_id", "clip_id", "takeover_us")}, "seed": seed} for (_, seed), case in cases.items()],
            policy=address, folder=folder, drive_s=suite["drive_s"], **needs, **how)
        with contextlib.closing(drives):
            for row in drives:
                adapter.check()
                yield {**row, **cases[row["episode_id"], row["seed"]]}


def _over(row: dict) -> bool:
    return row["failed"] is not None or row["reason"] in FOR_GOOD


def _fault(row: dict) -> Optional[str]:
    """What the policy itself did wrong in this case, if it did."""
    if row["reason"] in evaluator.POLICY_FAULTS:
        return row["reason"]
    return row.get("fault")


# ── the folder of a run ──────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _alone(folder: str):
    with open(os.path.join(folder, ".lock"), "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RunError(f"another process works on {folder}") from None
        yield


def rows_of(folder: str) -> Dict[Tuple[str, int], dict]:
    """The last row of every case and seed. A line that was cut off when the run was stopped is removed."""
    path, rows = os.path.join(folder, "rows.jsonl"), {}
    if not os.path.exists(path):
        return rows
    with open(path, "rb+") as fh:
        text = fh.read()
        whole = text.rfind(b"\n") + 1
        if whole < len(text):
            fh.truncate(whole)
    for line in text[:whole].splitlines():
        row = json.loads(line)
        rows[row["episode_id"], row["seed"]] = row
    return rows


def _write(path: str, write):
    """The file appears under its name only when it is complete."""
    write(path + ".tmp")
    os.replace(path + ".tmp", path)


def write_json(path: str, value: dict):
    def write(name):
        with open(name, "w", encoding="utf-8") as fh:
            json.dump(value, fh, indent=1)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
    _write(path, write)


def _write_table(path: str, rows: Sequence[dict], level: str):
    import pyarrow as pa
    import pyarrow.parquet as pq

    kinds = {NUMBERS: pa.float64(), POINTS: pa.list_(pa.list_(pa.float64())), "int64": pa.int64(), "string": pa.string(),
             "bool": pa.bool_()}
    schema = pa.schema([(name, kinds[kind]) for name, kind in columns(level).items()])
    _write(path, lambda name: pq.write_table(pa.Table.from_pylist([{k: row.get(k) for k in schema.names} for row in rows],
                                                                  schema=schema), name))


def summary(rows: Sequence[dict]) -> dict:
    """Shares and means over the judged cases. Reported only: a verdict comes from gate.py or compare_suites.py,
    which count drives, not cases, and so does everything that is said about a class (classes.py)."""
    judged = [r for r in rows if r["failed"] is not None]
    if not judged:
        return {"cases": 0, "failed": None, "score": None}
    out = {"cases": len(judged), "failed": sum(r["failed"] for r in judged) / len(judged),
           "score": sum(r["score"] for r in judged) / len(judged)}
    ends = collections.Counter(r["outcome"] for r in judged if r.get("outcome"))
    return {**out, "outcomes": dict(ends.most_common())} if ends else out


# ── a run ────────────────────────────────────────────────────────────────────────────────

def run(suite: dict, policy: str, *, seeds: int = 1, horizon_s: Optional[float] = None, step_s: Optional[float] = None,
        workers: int = 1, parallel: Optional[int] = None, runs: str = RUNS, policy_python: Optional[str] = None,
        policy_at: Optional[str] = None, alpasim_python: Optional[str] = None, registration: Optional[str] = None,
        undrivable: Optional[Dict[str, str]] = None) -> dict:
    """Run a policy on a suite, or what is missing of the run. Returns run.json as a dict, and in it as well the
    `folder` and the `rows`, one per case and seed in the order of the suite.

    `registration` is the hash of a gate that was registered before this run (gate.py). `undrivable` are the episodes that
    the simulator could not finish with the recorded driver, and why. Nobody else is asked to drive them."""
    sheet, level = registry.policy(policy), suite["level"]
    found, asked = suited(suite, sheet), plan_length(suite, sheet, horizon_s, step_s)
    if sheet["seeded"] is None:
        seeds = 1                       # it draws no numbers: every seed would give the same
    simulator = None if level == "open_loop" else _alpasim_version(alpasim_python)
    os.makedirs(runs, exist_ok=True)
    data = registry.dataset(suite["dataset"])
    dataset = check_inputs.dataset(
        get_adapter(suite["dataset"]), data, runs=runs, clips={clip: c["content"] for clip, c in suite["clips"].items()},
        sensors=found["sensors"])
    checks = {"dataset": check_inputs.insist(dataset, data)}
    log = os.path.join(runs, f".policy-{os.getpid()}-{policy}.log")
    try:
        with _policy(sheet, level, asked, python=policy_python, at=policy_at, log=log) as (asker, address, about):
            checks["policy"] = check_inputs.insist(
                check_inputs.policy(asker, sheet, asked, about, check_policy.cameras_of(sheet, data, found["converted"]),
                                    dataset["car"], runs=runs, log=log), sheet)
            code, weights = provenance.code(), about.get("weights") or {}
            identity = {"suite": suite["sha256"], "policy": registry.fingerprint(sheet), "weights": weights.get("sha256"),
                        "asked": asked, "seeds": seeds, "code": [code["code_sha256"], about.get("code_sha256")],
                        "converted": {name: [part["camera"] for part in view["from"]] for name, view in found["converted"].items()},
                        "evaluator": evaluator.EVALUATOR_VERSION, "simulator": simulator, "registration": registration}
            if weights.get("problem"):
                identity["weights"] = weights["problem"]
            run_id = f"{suite['name']}--{policy}--{provenance.text_hash(identity)[:10]}"
            folder = os.path.join(runs, run_id)
            os.makedirs(folder, exist_ok=True)
            with _alone(folder):
                if os.path.exists(log):
                    _keep_log(log, os.path.join(folder, "policy.log"))
                return _run(suite, sheet, found, checks, asked, identity, run_id, folder, code, about,
                            registry.with_own_cameras(asker, sheet, found["converted"]), address, level, seeds,
                            workers=workers, parallel=parallel, python=alpasim_python, undrivable=undrivable or {})
    finally:
        if os.path.exists(log):
            os.remove(log)


def _keep_log(log: str, kept: str):
    """Give the log of the server, which goes on writing it, a place in the folder of the run."""
    if os.path.exists(kept):
        os.replace(kept, kept + ".before")
    os.replace(log, kept)


def _run(suite, sheet, found, checks, asked, identity, run_id, folder, code, about, asker, address, level, seeds, *, workers,
         parallel, python, undrivable) -> dict:
    cases = [{**case, "seed": seed, "policy_seed": derive_seed(seed, case["episode_id"]),
              "drive_id": suite["clips"][case["clip_id"]]["drive"], "situation": suite["clips"][case["clip_id"]]["situation"]}
             for seed in range(1, seeds + 1) for case in suite["cases"]]
    rows = rows_of(folder)
    if not any(row["failed"] is not None and not _fault(row) for row in rows.values()):
        rows = {}                       # the policy never worked here, so nothing it did wrong counts

    def left() -> List[dict]:
        return [c for c in cases if (c["episode_id"], c["seed"]) not in rows or not _over(rows[c["episode_id"], c["seed"]])]

    todo = left()
    path = os.path.join(folder, "run.json")
    before = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            before = json.load(fh)
    remarks = [*found["remarks"], *checks["policy"]["remarks"]]
    if before.get("complete") and not todo:
        ordered = [rows[c["episode_id"], c["seed"]] for c in cases]
        # it can be older than the classes, or than what the sheets say now, for example about the policy's training
        now = {**before, "classes": before.get("classes") or classes.of_run(suite, ordered), "remarks": remarks}
        if now != before:
            write_json(path, now)
        return {**now, "folder": folder, "rows": ordered}

    record = {
        "run_id": run_id, "complete": False, "suite": suite["name"], "suite_sha256": suite["sha256"], "level": level,
        "dataset": suite["dataset"], "policy": sheet["name"], "policy_title": sheet["title"], "sheet": sheet,
        "fingerprint": identity["policy"], "adapted": found["reasons"], "converted": found["converted"],
        "remarks": remarks, "checks": checks,
        "weights": about.get("weights") or {}, **asked, "history_s": suite["history_s"], "drive_s": suite.get("drive_s"),
        "seeds": seeds, "registration": identity["registration"], "evaluator_version": identity["evaluator"],
        "code_sha": code["code_sha"], "code_sha256": code["code_sha256"], "policy_code_sha256": about.get("code_sha256"),
        "simulator_version": identity["simulator"], "machine": about.get("machine"), "policy_python": about.get("python"),
        "identity": identity, "started": [*before.get("started", []), {"at": provenance.now(), **provenance.machine()}],
        "finished_at": None}
    write_json(os.path.join(folder, "suite.json"), suite)
    write_json(path, record)
    print(f"[suite] {run_id}: {len(todo)} of {len(cases)} cases to do", flush=True)
    told, faults = time.monotonic(), 0
    with open(os.path.join(folder, "rows.jsonl"), "a", encoding="utf-8") as out:
        def note(row: dict) -> dict:
            row = {**evaluator.judged(row), "run_id": run_id, "suite": suite["name"], "dataset": suite["dataset"], "level": level,
                   "policy": sheet["name"], "machine": about.get("machine"), "finished_at": provenance.now()}
            row = rows[row["episode_id"], row["seed"]] = {k: row.get(k) for k in columns(level)}
            out.write(json.dumps(row) + "\n")
            out.flush()
            os.fsync(out.fileno())
            return row

        def do(some: List[dict]):
            nonlocal told, faults
            made = _open_loop(suite, asker, asked, some, workers) if level == "open_loop" else _closed_loop(
                suite, sheet, address, some, folder, run=run_id, python=python, parallel=parallel)
            with contextlib.closing(made):
                for n, row in enumerate(made, 1):
                    row = note(row)
                    faults += _fault(row) is not None
                    if faults >= ABORT_AFTER and not any(r["failed"] is not None and not _fault(r) for r in rows.values()):
                        raise RunError(f"{sheet['name']} has failed in all of the first {faults} cases, the last time with "
                                       f"{_fault(row)}: {row['detail']}. It is probably not set up right; {folder}/policy.log may say more")
                    if time.monotonic() - told > 30:
                        told = time.monotonic()
                        print(f"[suite] {n} of {len(some)}", flush=True)

        for case in todo:
            if case["episode_id"] in undrivable:
                note({**case, "status": "dropped", "reason": "undrivable", "detail": undrivable[case["episode_id"]]})
        do(left())
        again = left()
        if 0 < len(again) <= A_FEW * len(cases):
            print(f"[suite] {len(again)} of {len(cases)} cases got no score, and are tried once more", flush=True)
            do(again)
            for case in left() if sheet["needs"]["recording"] else ():
                row = rows[case["episode_id"], case["seed"]]
                if row["reason"] == "simulation_failed":
                    note({**row, "reason": "undrivable"})

    ordered = [rows[key] for key in ((c["episode_id"], c["seed"]) for c in cases) if key in rows]
    missing = collections.Counter(r["reason"] for r in ordered if not _over(r))
    timed = [r["plan_s"] / (r.get("plans") or 1) for r in ordered if r.get("plan_s") is not None]
    record.update(
        complete=not missing and len(ordered) == len(cases), finished_at=provenance.now(),
        cases=len(cases), scored=sum(r["failed"] is not None for r in ordered),
        policy_faults=dict(collections.Counter(filter(None, map(_fault, ordered)))),
        withdrawn=sum(r["reason"] == "withdrawn" for r in ordered), undrivable=sum(r["reason"] == "undrivable" for r in ordered),
        missing=dict(missing),
        plan_s=round(statistics.median(timed), 4) if timed else None, summary=summary(ordered),
        classes=classes.of_run(suite, ordered),
        renderer_version=next((r["renderer_version"] for r in ordered if r.get("renderer_version")), None))
    if record["complete"]:
        _write_table(os.path.join(folder, "cases.parquet"), ordered, level)
    write_json(path, record)
    return {**record, "folder": folder, "rows": ordered}


# ── what is printed ──────────────────────────────────────────────────────────────────────

def table(results: Sequence[dict]) -> str:
    """The results of several policies on one suite, side by side: share of failed cases and mean score, by class."""
    wide = [max(len(r["policy"]), 12) for r in results]

    def cells(parts):
        def cell(part):
            return f"{part['failed']:.0%} {part['score']:.3f}" if part["cases"] else "-"
        most = max(parts, key=lambda part: part["drives"])
        return f"{most['drives']:6d}{'*' if most['few'] else ' '}" + "".join(f"  {cell(part):>{w}}" for part, w in zip(parts, wide))

    # They are on one suite, so all have the same classes in the same order
    whole, *parts = [{**some[0], "of": some} for some in zip(*(r["classes"] for r in results))]
    lines = [f"{'':18}{'drives':>6} " + "".join(f"  {r['policy']:>{w}}" for r, w in zip(results, wide)), f"  {'all':<15} {cells(whole['of'])}",
             *classes.lines(parts, lambda part: cells(part["of"])),
             "  share of failed cases and mean score, averaged over drives"]
    if any(part["few"] for part in (whole, *parts)):
        lines.append(f"  * too few drives: without a single failure, a policy could still fail in more than {classes.SEEN:.0%} of its kind")
    return "\n".join(lines)


def report(results: Sequence[dict]):
    for r in results:
        said = [f"{r['cases']} cases"] + [f"{n} x {text}" for text, n in (
            *((evaluator.REASONS[k] + " (counts as failed)", n) for k, n in r["policy_faults"].items()),
            ("withdrawn from the dataset", r["withdrawn"]), (evaluator.REASONS["undrivable"], r.get("undrivable")),
            *((evaluator.REASONS[k] + " (to be repeated)", n) for k, n in r["missing"].items())) if n]
        print(f"\n{r['policy']}: {', '.join(said)}; {'complete' if r['complete'] else 'INCOMPLETE'}\n  {r['folder']}")
        for line in [*(f"adapted: {x}" for x in r["adapted"]), *(f"note: {x}" for x in (*r["remarks"], *r["checks"]["dataset"]["remarks"]))]:
            print(f"  {line}")
    print(f"\n{table(results)}")


def main(arguments: Optional[Sequence[str]] = None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--suite", required=True, help="its name in suites/, or a file")
    ap.add_argument("--policy", required=True, help="names of sheets in registry/policies/, with commas between them")
    ap.add_argument("--seeds", type=int, default=1, help="how often each case is run (%(default)s). Policies that draw no "
                                                         "numbers are run once")
    ap.add_argument("--horizon-s", type=float, help=f"open loop: length of the plans that are scored ({HORIZON_S:g}, or less "
                                                    "if the policy plans less)")
    ap.add_argument("--step-s", type=float, help=f"open loop: time between their points ({STEP_S:g})")
    add_places(ap)
    a = ap.parse_args(arguments)
    results = []
    try:
        suite, wanted = suites.load(a.suite), a.policy.split(",")
        if len(wanted) > 1 and (a.policy_python or a.policy_at):
            raise RunError("--policy-python and --policy-at are about one policy: give one")
        for name in wanted:
            results.append(run(suite, name, seeds=a.seeds, horizon_s=a.horizon_s, step_s=a.step_s, **places(a)))
    except (RuntimeError, suites.SuiteError, registry.SheetError) as error:
        if results:
            report(results)
        sys.exit(f"\n{error}")
    report(results)
    sys.exit(0 if all(r["complete"] for r in results) else 1)


def add_places(ap: argparse.ArgumentParser, policy: bool = True):
    """The options that say where and how something runs, not what. No result depends on them."""
    if policy:
        ap.add_argument("--policy-python", help="the interpreter that has the policy's libraries")
        ap.add_argument("--policy-at", help="host:port of a policy server that runs already, here or on another machine")
    ap.add_argument("--alpasim-python", help="closed loop: the interpreter that has AlpaSim (ALPASIM_PYTHON)")
    ap.add_argument("--workers", type=int, default=1, help="open loop: processes that load clips and score plans (%(default)s)")
    ap.add_argument("--parallel", type=int, help="closed loop: drives at the same time (as many as there are cores, up to 8)")
    ap.add_argument("--runs", default=RUNS, help="the folder of all runs (%(default)s)")


def places(a: argparse.Namespace, policy: bool = True) -> dict:
    return {k: getattr(a, k) for k in (*(("policy_python", "policy_at") if policy else ()), "alpasim_python", "workers",
                                       "parallel", "runs")}


if __name__ == "__main__":
    main()
