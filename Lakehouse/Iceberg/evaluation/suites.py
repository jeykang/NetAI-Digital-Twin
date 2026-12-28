#!/usr/bin/env python3
"""A suite is a fixed list of cases: which clip, and from which moment on.

    python suites.py build my-suite --dataset synthetic --level open_loop --clips all
    python suites.py build gold-closed --release ../user_data/releases/nvidia/2027-01.json \\
        --level closed_loop_tracks --clips gold --draw 230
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
    driver hits somebody's box, no policy can be blamed for it. It is also left out when the recorded
    driver reverses: AlpaSim makes the route from the recorded path, and refuses one that turns back.
  * `content` of a clip is a hash of its poses, boxes, route, road edges and cameras, not of its
    images. The runner refuses a clip that has changed, and a list that does not match its `sha256`.
  * `drive` is the recording that a clip was cut from. Clips of one drive resemble each other, so the
    gate counts drives, not clips.
  * A Gold release (nvidia_ingestion/release_gold.py) hands over its clips and, for closed loop, the
    moment in each at which the traffic ahead is heaviest. The policy takes over `lead_s` before it, or
    earlier if the drive would not fit into the rest of the clip. If the clip has no room for that,
    because the moment comes too early, it is left out. Without such a moment it is `takeover_s`, as in
    every other suite.
  * `--draw` takes clips at random, yet the same ones every time: in the order of a hash of their ids.
    A second clip of a drive comes after the first ones of all drives.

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

import alpasim_scene
import classes
import closed_loop
import evaluator
from provenance import text_hash
from registry import LEVELS
from scenario import Scenario

HERE = os.path.dirname(os.path.abspath(__file__))
FOLDER = os.path.join(HERE, "suites")
REASONS = {**evaluator.REASONS, "recorded_failure": "the recorded drive itself fails here",     # not to take a clip
           "early_peak": "the heaviest traffic comes too early in the clip",
           "turns_back": "the recorded driver reverses, and AlpaSim makes no route of such a path"}
# The longest plan of a policy with a sheet is 6.4 s, the longest history 3.5 s of images.
HORIZON_S, HISTORY_S = 6.4, 3.5
LEAD_S = 3.0        # from the takeover to the heaviest traffic, at least: time to notice it and to react
OF_RELEASE = {"gold": "clips in Gold", "control": "clips outside Gold", "all": "clips of the release"}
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
    return max((e.t_us for e in sc.ego if e.t_us <= t_us), default=sc.ego[0].t_us)


def _drive(adapter, clip_id: str) -> str:
    return adapter.clip_info(clip_id).drive_id or clip_id


def _listed(path: str) -> List[str]:
    """The clip ids of a file with one in each line, or in the first column of each line."""
    try:
        with open(path, encoding="utf-8") as fh:
            return [line.strip().split(",")[0] for line in fh if line.strip()]
    except UnicodeDecodeError as error:
        raise SuiteError(f"{path} is no text file with a clip id in each line") from error


def _at_random(adapter, clips: Sequence[str]) -> List[str]:
    """The clips in an order that has nothing to do with them and is the same every time. The gate counts drives, so a
    second clip of a drive comes after the first ones of all drives."""
    seen, order = collections.Counter(), []
    for clip_id in sorted(clips, key=text_hash):
        drive = _drive(adapter, clip_id)
        order.append((seen[drive], len(order), clip_id))
        seen[drive] += 1
    return [clip_id for *_, clip_id in sorted(order)]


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


def _takeover(sc: Scenario, suite: dict, peak_us: Optional[int] = None):
    """The closed-loop case of a clip as a list, or (reason, detail). It is about the moment `peak_us`, if there is one."""
    def missing(start):
        return closed_loop.not_covered(sc, start, suite["history_s"], suite["drive_s"])

    start = _pose_before(sc, sc.ego[0].t_us + round(suite["takeover_s"] * 1e6))
    if peak_us is not None:
        latest = _pose_before(sc, alpasim_scene.span_us(sc)[1] - round(suite["drive_s"] * 1e6) - 1)
        start = _pose_before(sc, min(latest, peak_us - round(suite["lead_s"] * 1e6)))
        if missing(start) and not missing(latest):
            return "early_peak", f"{(peak_us - sc.ego[0].t_us) / 1e6:.1f} s after its start"
    why = missing(start)
    if why:
        return "not_covered", why
    first = _pose_before(sc, start - round(suite["history_s"] * 1e6))
    poses = [e for e in alpasim_scene.recorded(sc) if e.t_us >= first]
    back = alpasim_scene.turns_back([(e.x, e.y) for e in poses])
    if back is not None:
        return "turns_back", f"{(poses[back].t_us - sc.ego[0].t_us) / 1e6:.1f} s after its start"
    end = start + round(suite["drive_s"] * 1e6)
    path = [[t, e.x, e.y, e.yaw] for t in range(start, end + 1, closed_loop.STEP_US) for e in (sc.ego_at(t),)]
    recorded = closed_loop.score_drive(sc, start, suite["drive_s"], path)
    if recorded["failed"]:
        return "recorded_failure", f"{recorded['outcome']} {recorded['collision_track'] or ''}".strip()
    return [{"episode_id": closed_loop.episode_id(sc.clip_id, start, suite["level"] == "closed_loop_images"),
             "clip_id": sc.clip_id, "takeover_us": start, **({"peak_us": peak_us} if "release" in suite else {})}]


def load_release(path: str) -> dict:
    """A Gold release, from the file that nvidia_ingestion/release_gold.py has written."""
    try:
        with open(path, encoding="utf-8") as fh:
            release = json.load(fh)
        if _hash(release) == release["sha256"]:
            return release
    except (OSError, ValueError, KeyError, AttributeError) as error:
        raise SuiteError(f"{path} cannot be read as a Gold release: {error!r}") from error
    raise SuiteError(f"{path} has been edited: its sha256 does not match. release_gold.py can write it again")


def build(adapter, name: str, level: str, clips, *, title: str = "", horizon_s: float = HORIZON_S,
          drive_s: float = closed_loop.DRIVE_S, history_s: float = HISTORY_S,
          takeover_s: float = closed_loop.TAKEOVER_S, lead_s: float = LEAD_S, release: Optional[dict] = None,
          without: Sequence[str] = (), draw: Optional[int] = None) -> dict:
    """Choose the cases of a suite. Deterministic: the same clips give the same suite.

    `clips` is a list of ids or, with a Gold `release` (load_release), "gold", "control" or "all" (OF_RELEASE). Of these,
    `without` leaves out all clips from the drives in other suites or in files with clip ids, such as those that a policy
    was trained on, and `draw` takes so many at random. Of a clip without a known drive only itself can be left out."""
    if level not in LEVELS:
        raise SuiteError(f"{level!r} is none of {sorted(LEVELS)}")
    if draw is not None and draw < 1:
        raise SuiteError(f"{draw} clips cannot be drawn")
    about, chosen = {clip["clip_id"]: clip for clip in release["clips"]} if release else {}, "listed clips"
    if isinstance(clips, str):
        if not release or clips not in OF_RELEASE:
            raise SuiteError(f"{clips!r} is no list of clips, " + (
                f"nor one of {sorted(OF_RELEASE)}" if release else "and there is no release to take them from"))
        chosen, clips = OF_RELEASE[clips], [k for k, clip in about.items() if clips == "all" or clip["gold"] == (clips == "gold")]
    if len(set(clips)) != len(clips):
        raise SuiteError("a clip is listed twice")
    unknown = [clip_id for clip_id in clips if release and clip_id not in about]
    if unknown:
        raise SuiteError(f"{len(unknown)} of {len(clips)} clips are not in the release {release['release']}: {unknown[:3]}")
    chosen = (f"{draw:,} drawn from " if draw else "all ") + f"{len(clips):,} {chosen}"
    if without:
        taken, others = set(), []
        for other in without:
            if os.path.isfile(other) and not other.endswith(".json"):
                ids = _listed(other)
                unknown = sum(adapter.clip_info(clip_id).drive_id is None for clip_id in ids)
                taken.update(_drive(adapter, clip_id) for clip_id in ids)
                others.append(f"{os.path.basename(other)} ({len(ids):,} clips"
                              + (f", {unknown:,} without a known drive)" if unknown else ")"))
                continue
            suite = load(other)
            if suite["dataset"] != adapter.name:
                raise SuiteError(f"{suite['name']} is a suite of {suite['dataset']}, not of {adapter.name}")
            taken.update(clip["drive"] for clip in suite["clips"].values())
            others.append(suite["name"])
        clips = [clip_id for clip_id in clips if _drive(adapter, clip_id) not in taken]
        chosen += f", {len(clips):,} of them from other drives than {', '.join(others)}"
    suite = {"name": name, "title": title, "level": level, "dataset": adapter.name,
             **({"release": release["release"], "release_sha256": release["sha256"]} if release else {}),
             **({"chosen": chosen} if release or without or draw else {}),
             **({"horizon_s": horizon_s} if level == "open_loop" else {"takeover_s": takeover_s, "drive_s": drive_s}),
             **({"lead_s": lead_s} if release and level != "open_loop" else {}),
             "history_s": history_s, "clips": {}, "cases": [], "left_out": []}
    try:
        light = classes.conditions(adapter, clips)
    except ValueError as error:
        raise SuiteError(str(error)) from error
    for clip_id in _at_random(adapter, clips) if draw else clips:
        if draw and len(suite["clips"]) == draw:
            break
        clip = about.get(clip_id, {})
        sc, *why = evaluator.load_clip(adapter, clip_id)
        cases = tuple(why) if sc is None else _decisions(sc, suite) if level == "open_loop" else _takeover(sc, suite, clip.get("peak_us"))
        if isinstance(cases, tuple):
            suite["left_out"].append({"clip_id": clip_id, "reason": cases[0], "detail": cases[1]})
            continue
        drive = adapter.clip_info(clip_id).drive_id
        if drive is None:
            suite["note"] = NO_DRIVES
        known = {"condition": light.get(clip_id), "traffic": clip.get("traffic"), "perception": clip.get("perception")}
        suite["clips"][clip_id] = {"drive": drive or clip_id, "situation": sc.meta.get("kind") or clip.get("why"),
                                   **{k: v for k, v in known.items() if v is not None}, "content": content(sc)}
        suite["cases"] += cases
    if not suite["cases"] or draw and len(suite["clips"]) < draw:
        raise SuiteError(f"{len(suite['clips']) or 'none'} of {len(clips)} clips {'has' if len(suite['clips']) < 2 else 'have'} "
                         f"a case{f', not {draw}' if draw else ''}: {suite['left_out'][:3]}")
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
             **{k: suite["clips"][case["clip_id"]].get(k) for k in classes.ASPECTS}, **length} for case in suite["cases"]]


def left_out(suite: dict) -> str:
    """Why clips have no case in a suite, with their number for each reason, or an empty text."""
    found = collections.Counter(x["reason"] for x in suite["left_out"])
    return ", ".join(f"{n} x {REASONS[reason]}" for reason, n in found.most_common())


def _count(suite: dict) -> str:
    drives = {c["drive"] for c in suite["clips"].values()}
    blind = sum(suite["level"] == "open_loop" and case["episode_id"].endswith(":a") for case in suite["cases"])
    return "\n  ".join(filter(None, [
        f"{suite['name']}: {len(suite['cases'])} cases of {len(suite['clips'])} clips from {len(drives)} drives, "
        f"{LEVELS[suite['level']]}, {suite['dataset']}, sha256 {suite['sha256'][:12]}" + (
            f"; left out: {left_out(suite)}" if suite["left_out"] else ""),
        suite.get("release") and f"from the Gold release {suite['release']} (sha256 {suite['release_sha256'][:12]})",
        suite.get("chosen"),
        suite.get("note"),
        blind and f"{blind} cases have no images: a policy that needs some cannot complete a run on this suite"]))


def main(arguments: Optional[Sequence[str]] = None):
    from adapters import ADAPTERS, get_adapter

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    does = ap.add_subparsers(dest="what", required=True)
    b = does.add_parser("build", help="choose the cases and write suites/<name>.json")
    b.add_argument("name")
    data = b.add_mutually_exclusive_group(required=True)
    data.add_argument("--dataset", choices=sorted(ADAPTERS))
    data.add_argument("--release", help="a Gold release, as a file of nvidia_ingestion/release_gold.py. It names the dataset")
    b.add_argument("--level", required=True, choices=sorted(LEVELS))
    b.add_argument("--clips", required=True, help="clip ids with commas between them, a file with one in each line, or 'all'. "
                   "With a release also 'gold', or 'control' for its clips that are not in Gold")
    b.add_argument("--draw", type=int, help="take this many of them, at random")
    b.add_argument("--without", default="", help="leave out the drives of these suites, or of the clips listed in these files, "
                   "for example of those that a policy was trained on (with commas between them)")
    b.add_argument("--title", default="", help="what it is for, in a few words")
    b.add_argument("--horizon-s", type=float, default=HORIZON_S, help="open loop: longest plan (%(default)s)")
    b.add_argument("--drive-s", type=float, default=closed_loop.DRIVE_S, help="closed loop: length of a drive (%(default)s)")
    b.add_argument("--takeover-s", type=float, default=closed_loop.TAKEOVER_S,
                   help="closed loop: when the policy takes over, from the start of the clip on (%(default)s)")
    b.add_argument("--lead-s", type=float, default=LEAD_S, help="closed loop, from a release: how long before the heaviest "
                   "traffic it takes over at the latest (%(default)s)")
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
            release = load_release(a.release) if a.release else None
            adapter = get_adapter(release["dataset"] if release else a.dataset)
            if a.clips in OF_RELEASE and (release or a.clips != "all"):
                clips = a.clips
            elif os.path.exists(a.clips):
                clips = _listed(a.clips)
            else:
                clips = list(adapter.list_clips()) if a.clips == "all" else a.clips.split(",")
            suite = build(adapter, a.name, a.level, clips, title=a.title, horizon_s=a.horizon_s, drive_s=a.drive_s,
                          history_s=a.history_s, takeover_s=a.takeover_s, lead_s=a.lead_s, release=release,
                          without=list(filter(None, a.without.split(","))), draw=a.draw)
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
