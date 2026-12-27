#!/usr/bin/env python3
"""A suite is a fixed list of cases: which clip, and from which moment on.

    python suites.py build my-suite --dataset synthetic --level open_loop --clips all
    python suites.py check                  # are the suites, and the clips behind them, what they were?
    python suites.py export synthetic-closed --out /tmp

Without one, every policy gets decision times of its own: they move with the horizon of its plans and
with whether it needs images (evaluator.decision_times). Two policies are compared on the same cases,
so the cases are chosen once, for all policies, and kept in suites/<name>.json:

  * Around every case there is room for the longest plan and the longest history that any policy may
    need (`horizon_s` or `drive_s`, `history_s`). A policy with a shorter plan is scored on less of it.
  * Every case begins at a recorded pose. Between two poses, the start of a plan and the start of the
    recorded path would be different places.
  * A closed-loop case is left out, with the reason, when the recorded drive itself fails in it. If the
    driver hits somebody's box, no policy can be blamed for it.
  * `content` of a clip is a hash of its poses, boxes, route, road edges and cameras, not of its
    images. The runner refuses a clip that has changed, and a list that does not match its `sha256`.
  * `drive` is the recording that a clip was cut from. Clips of one drive resemble each other, so the
    gate counts drives, not clips.

A suite is never edited. Another list is another suite, with another name.
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import sys
from typing import List, Optional, Sequence

import closed_loop
import evaluator
from provenance import text_hash
from registry import LEVELS
from scenario import Scenario

HERE = os.path.dirname(os.path.abspath(__file__))
FOLDER = os.path.join(HERE, "suites")
REASONS = {**evaluator.REASONS, "recorded_failure": "the recorded drive itself fails here"}     # not to take a clip
# The longest plan of a policy with a sheet is 6.4 s, the longest history 3.5 s of images.
HORIZON_S, HISTORY_S = 6.4, 3.5
NO_DRIVES = ("the dataset does not say which clips are from one drive, so each counts as a drive of its own. "
             "If some of them share a drive, a verdict is less certain than it says")


class SuiteError(ValueError):
    """A suite does not exist, or it or a clip in it is not what it was."""


def content(sc: Scenario) -> str:
    """Hash of everything about a clip that a score depends on, except the images. The numbers are
    rounded, since another machine can compute another last digit, but not to fewer digits than data
    is usually written with: half of the values would lie close to where rounding goes the other way."""
    def even(*values):
        return [round(float(v), 6) for v in values]

    return text_hash([
        [[e.t_us, *even(e.x, e.y, e.yaw, e.vx, e.vy, e.z, e.qx, e.qy, e.qz, e.qw, e.ax, e.ay)] for e in sc.ego],
        [[track, [[b.t_us, *even(b.x, b.y, b.yaw, b.length, b.width), b.label] for b in boxes]]
         for track, boxes in sorted(sc.agents.items())],
        even(sc.ego_length, sc.ego_width, sc.ego_center),
        None if sc.route is None else [even(*point) for point in sc.route],
        None if sc.road_edges is None else [[even(*point) for point in line] for line in sc.road_edges],
        [[c.name, c.width, c.height, c.model, *even(c.fx, c.fy, c.cx, c.cy, *c.position, *c.rotation, *c.distortion)]
         for _, c in sorted(sc.cameras.items())]])


def _hash(suite: dict) -> str:
    return text_hash({k: v for k, v in suite.items() if k != "sha256"})


def _pose_before(sc: Scenario, t_us: int) -> int:
    return max(e.t_us for e in sc.ego if e.t_us <= t_us)


def _decisions(sc: Scenario, suite: dict):
    """The open-loop cases of a clip as a list, or (reason, detail). Where a clip has images, they are there
    for every case, so that policies that need them get the same cases as those that do not."""
    images = sc.sensor_span_us() is not None
    times = evaluator.decision_times(sc, require_sensors=images, horizon_s=suite["horizon_s"],
                                     history_s=suite["history_s"])
    if not times:
        return evaluator.no_decision(sc)
    starts = sorted({_pose_before(sc, t) for t in times})
    return [{"episode_id": evaluator.episode_id(sc.clip_id, t, images), "clip_id": sc.clip_id, "t0_us": t} for t in starts]


def _takeover(sc: Scenario, suite: dict):
    """The closed-loop case of a clip as a list, or (reason, detail)."""
    start = _pose_before(sc, sc.ego[0].t_us + round(suite["takeover_s"] * 1e6))
    why = closed_loop.not_covered(sc, start, suite["history_s"], suite["drive_s"])
    if why:
        return "not_covered", why
    end = start + round(suite["drive_s"] * 1e6)
    path = [[t, e.x, e.y, e.yaw] for t in range(start, end + 1, closed_loop.STEP_US) for e in (sc.ego_at(t),)]
    recorded = closed_loop.score_drive(sc, start, suite["drive_s"], path)
    if recorded["failed"]:
        return "recorded_failure", f"{recorded['outcome']} {recorded['collision_track'] or ''}".strip()
    return [{"episode_id": closed_loop.episode_id(sc.clip_id, start, suite["level"] == "closed_loop_images"),
             "clip_id": sc.clip_id, "takeover_us": start}]


def build(adapter, name: str, level: str, clips: Sequence[str], *, title: str = "", horizon_s: float = HORIZON_S,
          drive_s: float = closed_loop.DRIVE_S, history_s: float = HISTORY_S,
          takeover_s: float = closed_loop.TAKEOVER_S) -> dict:
    """Choose the cases of a suite. Deterministic: the same clips give the same suite."""
    suite = {"name": name, "title": title, "level": level, "dataset": adapter.name,
             **({"horizon_s": horizon_s} if level == "open_loop" else {"takeover_s": takeover_s, "drive_s": drive_s}),
             "history_s": history_s, "clips": {}, "cases": [], "left_out": []}
    if level not in LEVELS:
        raise SuiteError(f"{level!r} is none of {sorted(LEVELS)}")
    if len(set(clips)) != len(clips):
        raise SuiteError("a clip is listed twice")
    for clip_id in clips:
        sc, *why = evaluator.load_clip(adapter, clip_id)
        cases = tuple(why) if sc is None else (_decisions if level == "open_loop" else _takeover)(sc, suite)
        if isinstance(cases, tuple):
            suite["left_out"].append({"clip_id": clip_id, "reason": cases[0], "detail": cases[1]})
            continue
        drive = adapter.clip_info(clip_id).drive_id
        if drive is None:
            suite["note"] = NO_DRIVES
        suite["clips"][clip_id] = {"drive": drive or clip_id, "situation": sc.meta.get("kind"), "content": content(sc)}
        suite["cases"] += cases
    if not suite["cases"]:
        raise SuiteError(f"none of {len(clips)} clips has a case: {suite['left_out'][:3]}")
    return {**suite, "sha256": _hash(suite)}


def names() -> List[str]:
    return sorted(os.path.basename(f)[:-len(".json")] for f in glob.glob(os.path.join(FOLDER, "*.json")))


def load(name: str) -> dict:
    """The suite with this name in suites/, or in this file. Refused unless its hash is right."""
    path = name if name.endswith(".json") else os.path.join(FOLDER, f"{name}.json")
    if not os.path.exists(path):
        raise SuiteError(f"there is no suite {name!r}, only {names()}")
    with open(path, encoding="utf-8") as fh:
        suite = json.load(fh)
    if _hash(suite) != suite.get("sha256"):
        raise SuiteError(f"{path} has been edited: its sha256 does not match. Build a suite with another name instead")
    return suite


def save(suite: dict, folder: str = FOLDER) -> str:
    """Write a suite. One that exists already stays as it is."""
    path = os.path.join(folder, f"{suite['name']}.json")
    if os.path.exists(path):
        if load(path)["sha256"] != suite["sha256"]:
            raise SuiteError(f"{path} exists and has other cases. A suite is never edited: choose another name")
        return path
    os.makedirs(folder, exist_ok=True)
    lines = [f'"{key}": {{\n' + ",\n".join(f"  {json.dumps(k)}: {json.dumps(v)}" for k, v in value.items()) + "\n}"
             if key == "clips" else f'"{key}": [\n' + ",\n".join(f"  {json.dumps(v)}" for v in value) + "\n]"
             if key in ("cases", "left_out") and value else f'"{key}": {json.dumps(value)}' for key, value in suite.items()]
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        fh.write("{\n" + ",\n".join(lines) + "\n}\n")
    os.replace(path + ".tmp", path)
    return path


def changed(suite: dict, sc: Scenario) -> Optional[str]:
    """What to say if the clip is no longer the one that the suite was made of."""
    found, frozen = content(sc), suite["clips"][sc.clip_id]["content"]
    return None if found == frozen else (
        f"{suite['name']}: {sc.clip_id} is not what it was when the suite was made ({found[:12]}, not {frozen[:12]}). "
        "Scores from before and after cannot be compared")


def verified(suite: dict, adapter, clip_id: str) -> Scenario:
    """The clip, or SuiteError if it is gone or has changed."""
    sc, reason, detail = evaluator.load_clip(adapter, clip_id)
    problem = changed(suite, sc) if sc is not None else (
        f"{suite['name']}: {clip_id}: {evaluator.REASONS[reason]}" + (f": {detail}" if detail else ""))
    if problem:
        raise SuiteError(problem)
    return sc


def cases_of(suite: dict) -> List[dict]:
    """The cases with everything about them, as rows."""
    length = {k: suite[k] for k in ("horizon_s", "drive_s", "history_s") if k in suite}
    return [{"suite": suite["name"], "suite_sha256": suite["sha256"], "dataset": suite["dataset"],
             "level": suite["level"], **case, "drive_id": suite["clips"][case["clip_id"]]["drive"],
             "situation": suite["clips"][case["clip_id"]]["situation"], **length} for case in suite["cases"]]


def _count(suite: dict) -> str:
    left = collections.Counter(x["reason"] for x in suite["left_out"])
    drives = {c["drive"] for c in suite["clips"].values()}
    blind = sum(suite["level"] == "open_loop" and case["episode_id"].endswith(":a") for case in suite["cases"])
    return "\n  ".join(filter(None, [
        f"{suite['name']}: {len(suite['cases'])} cases of {len(suite['clips'])} clips from {len(drives)} drives, "
        f"{LEVELS[suite['level']]}, {suite['dataset']}, sha256 {suite['sha256'][:12]}" + (
            "; left out: " + ", ".join(f"{n} x {REASONS[reason]}" for reason, n in left.most_common()) if left else ""),
        suite.get("note"),
        blind and f"{blind} cases have no images: a policy that needs some cannot complete a run on this suite"]))


def main(arguments: Optional[Sequence[str]] = None):
    from adapters import ADAPTERS, get_adapter

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    does = ap.add_subparsers(dest="what", required=True)
    b = does.add_parser("build", help="choose the cases and write suites/<name>.json")
    b.add_argument("name")
    b.add_argument("--dataset", required=True, choices=sorted(ADAPTERS))
    b.add_argument("--level", required=True, choices=sorted(LEVELS))
    b.add_argument("--clips", required=True, help="clip ids with commas between them, a file with one in each line, or 'all'")
    b.add_argument("--title", default="", help="what it is for, in a few words")
    b.add_argument("--horizon-s", type=float, default=HORIZON_S, help="open loop: longest plan (%(default)s)")
    b.add_argument("--drive-s", type=float, default=closed_loop.DRIVE_S, help="closed loop: length of a drive (%(default)s)")
    b.add_argument("--takeover-s", type=float, default=closed_loop.TAKEOVER_S,
                   help="closed loop: when the policy takes over, from the start of the clip on (%(default)s)")
    b.add_argument("--history-s", type=float, default=HISTORY_S, help="what is recorded before every case (%(default)s)")
    b.add_argument("--folder", default=FOLDER)
    c = does.add_parser("check", help="compare the suites with their hashes and with the clips as they are now")
    c.add_argument("names", nargs="*")
    e = does.add_parser("export", help="write <name>.parquet, a row per case, and <name>.txt, a clip per line")
    e.add_argument("name")
    e.add_argument("--out", required=True, help="folder")
    a = ap.parse_args(arguments)
    try:
        if a.what == "build":
            adapter = get_adapter(a.dataset)
            if os.path.exists(a.clips):
                with open(a.clips, encoding="utf-8") as fh:
                    clips = [line.strip().split(",")[0] for line in fh if line.strip()]
            else:
                clips = list(adapter.list_clips()) if a.clips == "all" else a.clips.split(",")
            suite = build(adapter, a.name, a.level, clips, title=a.title, horizon_s=a.horizon_s, drive_s=a.drive_s,
                          history_s=a.history_s, takeover_s=a.takeover_s)
            print(f"{_count(suite)}\nwrote {save(suite, a.folder)}")
        elif a.what == "check":
            for name in a.names or names():
                suite = load(name)
                adapter = get_adapter(suite["dataset"])
                for clip_id in suite["clips"]:
                    verified(suite, adapter, clip_id)
                print(f"{_count(suite)}\n  unchanged")
        else:
            import pyarrow as pa
            import pyarrow.parquet as pq

            suite = load(a.name)
            os.makedirs(a.out, exist_ok=True)
            pq.write_table(pa.Table.from_pylist(cases_of(suite)), os.path.join(a.out, f"{suite['name']}.parquet"))
            with open(os.path.join(a.out, f"{suite['name']}.txt"), "w", encoding="utf-8") as fh:
                fh.writelines(f"{clip_id}\n" for clip_id in suite["clips"])
            print(_count(suite))
    except SuiteError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
