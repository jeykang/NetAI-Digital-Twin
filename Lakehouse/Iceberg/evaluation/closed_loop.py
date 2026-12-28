#!/usr/bin/env python3
"""The closed-loop evaluator. A policy takes over a recorded drive, AlpaSim moves the vehicle by its
plans, ten a second, and the drive that comes of it is scored.

    python closed_loop.py --policy route_idm --clips bend-01,crossing-02 --folder /tmp/drives

The others drive as they did in the recording: they do not react. AlpaSim has a Python of its own
(--alpasim-python, or ALPASIM_PYTHON), in which alpasim_drive.py runs. README.md says how to install it.

A drive ends in one of these, whichever comes first (`outcome`):

  collision      the vehicle runs into somebody. Contacts from behind and while it stands do not count, as in open loop
  off-road       its box crosses the edge of the road, where the dataset says where that is
  policy-fault   the policy raises an error or returns no usable plan (`fault`, one of evaluator.REASONS)
  no-progress    by the end it has covered less than a fifth of the distance of the recorded driver
  clean          none of them. Without road edges nobody can tell, and there is no outcome

`failed` is true for the first four. `score` is 0 for a failed drive and otherwise MF-PDMS' weighted
part: progress over the whole drive, the time to collision and comfort in windows of four seconds.
A drive that the simulator could not finish says nothing about the policy: it has a `reason` in the
place of a score, and has to be repeated.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import glob
import json
import math
import os
import re
import subprocess
import sys
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

import numpy as np

import alpasim_scene
import evaluator
from metrics import WEIGHTS, Pose, _corners, mf_pdms, no_collision, obb_overlap
from policies import Way
from policy_client import started
from scenario import AgentBox, Scenario, derive_seed

HERE = os.path.dirname(os.path.abspath(__file__))
STEP_US = 100_000                       # between two plans, and between two poses of a drive
SHUTTER_US = 10_000                     # how long an image takes
WARMUP_S = 2.0                          # what a policy has seen of the drive when it takes over
TAKEOVER_S, DRIVE_S = 4.0, 12.0         # into the clip, and from there on
WINDOW_S, WINDOW_STEP_S = 4.0, 0.5      # the windows are scored like a decision in open loop
# nuPlan's rule: a planner that covers less than this part of the expert's way does not make progress.
MIN_PROGRESS = 0.2
MIN_RECORDED_M = 5.0                    # unless the recorded driver has hardly moved
# At most so many drives at a time. Each keeps a core busy with its controller. Two of them share a process of
# AlpaSim's, but another one only pays when it gets so many drives to do.
PARALLEL, DRIVES_PER_PROCESS = 8, 20
# How a drive is served, and the word for it in an episode_id (episodes.py).
SERVING_MODE = {"tracks": "closedloop-tracks", "standin": "closedloop-standin"}


def episode_id(clip_id: str, takeover_us: int, images: bool) -> str:
    return f"{clip_id}:{'standin' if images else 'tracks'}:{int(takeover_us)}"


def settings(sheet: dict, data: dict) -> dict:
    """What a policy needs in closed loop on a dataset, from the sheets of both: arguments of drives()."""
    from registry import images, own_cameras

    seen = images(sheet)
    history = max([WARMUP_S, *((n - 1) * apart for _, n, apart in seen)])
    return {"warmup_s": math.ceil(history * 10 - 1e-9) / 10, "cameras": tuple(camera for camera, _, _ in seen),
            "camera_set": own_cameras(sheet, data), "send_recording": bool(sheet["needs"]["recording"])}


def not_covered(sc: Scenario, takeover_us: int, warmup_s: float, drive_s: float) -> Optional[str]:
    """Why the clip does not reach far enough for a drive, or None."""
    start, end = takeover_us - round(warmup_s * 1e6), takeover_us + round(drive_s * 1e6)
    labels, (first, last) = sc.agent_span_us(), alpasim_scene.span_us(sc)
    # Some room at both ends: the shutter of the first image opens before the first pose that is needed.
    if labels is None or start < labels[0] - evaluator.COVERAGE_SLACK_US or start - SHUTTER_US < first or end >= last:
        return f"ego motion {sc.span_us()} and actor labels {labels} do not cover [{start}, {end}]"
    return None


# ── what a drive is worth ────────────────────────────────────────────────────────────────

def _leaves_road(sc: Scenario, poses: Sequence[Pose]) -> Optional[int]:
    """When the vehicle's box first touches an edge of the road."""
    lines = [np.asarray(line, float) for line in sc.road_edges if len(line) > 1]
    if not lines:
        return None
    a, b = np.concatenate([line[:-1] for line in lines]), np.concatenate([line[1:] for line in lines])
    along, reach = b - a, math.hypot(sc.ego_length, sc.ego_width) / 2
    length2 = np.maximum((along ** 2).sum(1), 1e-12)
    for p in poses:
        middle = np.array([p.x + sc.ego_center * math.cos(p.yaw), p.y + sc.ego_center * math.sin(p.yaw)])
        f = np.clip(((middle - a) * along).sum(1) / length2, 0.0, 1.0)[:, None]
        near = np.flatnonzero(np.linalg.norm(a + f * along - middle, axis=1) <= reach)
        box = _corners(*middle, p.yaw, sc.ego_length, sc.ego_width)
        if any(obb_overlap(box, [tuple(a[i]), tuple(b[i])]) for i in near):
            return p.t_us
    return None


def _length(poses: Sequence[Pose]) -> float:
    return sum(math.dist((p.x, p.y), (q.x, q.y)) for p, q in zip(poses, poses[1:]))


def score_drive(sc: Scenario, takeover_us: int, drive_s: float, path: Sequence[Sequence[float]],
                actors: Optional[Dict[str, List[AgentBox]]] = None, fault: Optional[str] = None) -> dict:
    """What a drive is worth, from its path alone: [t_us, x, y, yaw] every 0.1 s from the takeover on.

    `actors` are the boxes the vehicle drove among, by default the recorded ones. `fault` says that the
    policy ended the drive itself, and why. A stored path can be scored again when the metrics have
    changed, without the policy and without the simulator."""
    actors = sc.agents if actors is None else actors
    poses = [Pose(int(t), x, y, yaw) for t, x, y, yaw in path]
    start, driven = poses[0], poses[1:]
    size = sc.ego_length, sc.ego_width
    recorded = [start_of(sc, takeover_us), *evaluator.human_future(sc, takeover_us, round(drive_s * 10), 0.1)]
    recorded_m, driven_m = _length(recorded), _length(poses)

    ends = []                           # (when, order at the same moment, outcome, with whom)
    free, contact = no_collision(driven, actors, *size, start, sc.ego_center) if driven else (1.0, {})
    if not free:
        ends.append((contact["collision_t_us"], 0, "collision", contact["collision_track"]))
    if sc.road_edges is not None:
        left = _leaves_road(sc, driven)
        if left is not None:
            ends.append((left, 1, "off-road", None))
    if fault is not None:
        ends.append((poses[-1].t_us, 2, "policy-fault", None))
    elif recorded_m > MIN_RECORDED_M and driven_m < MIN_PROGRESS * recorded_m:
        ends.append((poses[-1].t_us, 3, "no-progress", None))
    end_us, _, outcome, track = min(ends) if ends else (
        poses[-1].t_us, None, "clean" if sc.road_edges is not None else None, None)

    way = Way([(p.x, p.y) for p in recorded])
    until = [p for p in poses if p.t_us <= end_us]
    parts = {"ttc": [], "hc": [], "ec": []}
    at = {p.t_us: p for p in poses}
    before = [Pose(e.t_us, e.x, e.y, e.yaw) for e in sc.ego if e.t_us < takeover_us] + poses
    for w in range(int(drive_s / WINDOW_S + 1e-9)):
        t0 = takeover_us + round(w * WINDOW_S * 1e6)
        window = [at.get(t0 + round((k + 1) * WINDOW_STEP_S * 1e6)) for k in range(round(WINDOW_S / WINDOW_STEP_S))]
        if window[-1] is None or window[-1].t_us > end_us:
            break
        history = [p for p in before if t0 - round(evaluator.HISTORY_S * 1e6) <= p.t_us <= t0]
        scores = mf_pdms(window, [], history, actors, *size, sc.ego_center)
        for name, values in parts.items():
            values.append(scores[name])
    values = {name: sum(v) / len(v) if v else None for name, v in parts.items()}
    values["ep"] = min(1.0, driven_m / recorded_m) if recorded_m >= 1.0 else 1.0
    return {
        "outcome": outcome, "failed": bool(ends), "end_us": end_us, "collision_track": track, "fault": fault,
        "score": 0.0 if ends else sum(WEIGHTS[k] * values[k] for k in WEIGHTS) / sum(WEIGHTS.values()),
        **values, "dist_m": round(_length(until), 3), "recorded_m": round(recorded_m, 3),
        "progress": round(driven_m / recorded_m, 4) if recorded_m >= 1.0 else None,
        "max_gap_m": round(max(math.dist((p.x, p.y), way.at(way.locate(p.x, p.y)[0])) for p in until), 3)}


def start_of(sc: Scenario, takeover_us: int) -> Pose:
    e = sc.ego_at(takeover_us)
    return Pose(takeover_us, e.x, e.y, e.yaw)


# ── the drives ───────────────────────────────────────────────────────────────────────────

def _in_clip(sc: Scenario, takeover_us: int, file: str) -> Tuple[list, Dict[str, List[AgentBox]]]:
    """(path from the takeover on, boxes) of a drive in the frame and on the clock of the clip."""
    at = alpasim_scene.placement(sc)
    with np.load(file) as d:
        stamps = [int(t) - at.later_us for t in d["t_us"]]
        # Rounded to what is stored, so that a stored drive gets the same score again.
        path = [[t, round(x + at.x, 3), round(y + at.y, 3), round(yaw, 5)]
                for t, (x, y, yaw) in zip(stamps, d["ego"].tolist()) if t >= takeover_us]
        boxes = {}
        for name, label, (length, width), track in zip(d["names"].tolist(), d["labels"].tolist(),
                                                       d["sizes"].tolist(), d["actors"].tolist()):
            boxes[name] = [AgentBox(t, name, x + at.x, y + at.y, yaw, length, width, label)
                           for t, (x, y, yaw) in zip(stamps, track) if x == x]
    return path, boxes


def _file_name(text: str) -> str:
    return re.sub(r"[^\w.-]", "_", text)


def _without_drive(case: dict, reason: str, detail: Optional[str]) -> dict:
    evaluator.dropped_case(case["clip_id"], case["takeover_us"], reason, detail)
    return {**case, "status": "dropped", "reason": reason, "detail": detail}


def drives(adapter, cases: Sequence[dict], *, policy: str, folder: str, drive_s: float = DRIVE_S,
           warmup_s: float = WARMUP_S, cameras: Sequence[str] = (), camera_set: Optional[str] = None,
           renderer: Optional[str] = None, send_recording: bool = False, python: Optional[str] = None, parallel: Optional[int] = None,
           alpasim_scores: bool = False, run: str = "drives") -> Iterator[dict]:
    """Drive every case and yield its row as soon as it is over: the case, `status` "scored" or
    "dropped", what score_drive() says, the path, and what it takes to find the drive again.

    A case has an `episode_id`, `clip_id`, `takeover_us` and `seed`. `policy` is the address of a policy
    server. With `cameras`, their images come from `renderer`, or from stand_in.py if there is none. They are those of
    the clip, or with a `camera_set` of the registry those of the policy: the simulated vehicle carries them then.
    `alpasim_scores` adds AlpaSim's own metrics, which costs as much time as the drives themselves.
    The folder keeps the scenes, AlpaSim's logs and the boxes of every drive."""
    folder = os.path.abspath(folder)
    os.makedirs(os.path.join(folder, "scenes"), exist_ok=True)
    for old in glob.glob(os.path.join(folder, "scenes", "*.usdz")):
        os.remove(old)                                          # AlpaSim reads whatever lies there
    todo, uuids, lens, own = [], {}, {}, None
    if camera_set:
        import registry

        own = registry.camera_set(camera_set)
    for k, case in enumerate(cases):
        sc, reason, detail = evaluator.load_clip(adapter, case["clip_id"])
        if sc is None:
            yield _without_drive(case, reason, detail)
            continue
        if own:
            sc = dataclasses.replace(sc, cameras=own)
        short = not_covered(sc, case["takeover_us"], warmup_s, drive_s)
        if short:
            yield _without_drive(case, "not_covered", short)
            continue
        shown = {name: (sc.cameras[name].width, sc.cameras[name].height) for name in cameras if name in sc.cameras}
        lens = lens or shown
        if len(shown) < len(cameras) or shown != lens:
            yield _without_drive(case, "no_images", f"the clip has the cameras {shown}, the first one had {lens}")
            continue
        if sc.clip_id not in uuids:
            uuids[sc.clip_id] = alpasim_scene.write(
                sc, os.path.join(folder, "scenes", _file_name(sc.clip_id) + ".usdz"))
        todo.append({"case": k, "name": _file_name(f"{case['episode_id']}-{case['seed']}"), "clip_id": sc.clip_id,
                     "scene_uuid": uuids[sc.clip_id], "seed": case["seed"],
                     "policy_start_us": alpasim_scene.policy_start_us(sc, case["takeover_us"])})
    if not todo:
        return
    parallel = parallel or min(PARALLEL, os.cpu_count() or 1)
    job = {"run": run, "folder": folder, "scenes": os.path.join(folder, "scenes"), "policy": policy, "cases": todo,
           "cameras": [{"logical_id": n, "width": w, "height": h} for n, (w, h) in lens.items()], "image_format": "png",
           "send_recording": send_recording, "warmup_steps": round(warmup_s * 10), "steps": round(drive_s * 10),
           "parallel": parallel, "processes": min(math.ceil(parallel / 2), math.ceil(len(todo) / DRIVES_PER_PROCESS)),
           "scorers": 2 if alpasim_scores else 0}
    draw = started("the stand-in renderer", [sys.executable, os.path.join(HERE, "stand_in.py"), "--dataset", adapter.name,
                                             *(["--camera-set", camera_set] if camera_set else [])],
                   log=os.path.join(folder, "renderer.log")) if cameras and renderer is None else (
        contextlib.nullcontext(renderer))
    with draw as job["renderer"]:
        versions = None
        for told in _alpasim(job, python or os.environ.get("ALPASIM_PYTHON") or sys.executable):
            if versions is None:
                versions = {k: told[k] for k in ("simulator_version", "renderer_version")}
                continue
            if told["error"] is not None:
                # AlpaSim would go on and fail every other drive in the same way.
                for what, address in (("policy server", policy), ("renderer", job["renderer"])):
                    if address and not _answers(address):
                        raise RuntimeError(f"the {what} at {address} no longer answers: {told['error'][:300]}")
            yield _row(adapter, cases[told["case"]], told, drive_s, warmup_s, folder,
                       {**versions, "scene_uuid": uuids[cases[told["case"]]["clip_id"]]})


def _answers(address: str) -> bool:
    import grpc

    with grpc.insecure_channel(address) as channel:
        try:
            grpc.channel_ready_future(channel).result(timeout=5)
        except grpc.FutureTimeoutError:
            return False
    return True


def _alpasim(job: dict, python: str) -> Iterator[dict]:
    """What alpasim_drive.py tells while it works on the job."""
    path, log = (os.path.join(job["folder"], name) for name in ("job.json", "alpasim.log"))
    with open(path, "w") as fh:
        json.dump(job, fh, indent=1)
    # AlpaSim connects to addresses on this machine or in this network, for which no web proxy is needed.
    near = ",".join({"127.0.0.1", "localhost", *(a.rsplit(":", 1)[0] for a in (job["policy"], job["renderer"]) if a)})
    with open(log, "ab") as said:
        child = subprocess.Popen([python, os.path.join(HERE, "alpasim_drive.py"), path], stdout=subprocess.PIPE,
                                 stderr=said, text=True, env={**os.environ, "no_grpc_proxy": near})
    done = 0
    try:
        for line in child.stdout:
            yield json.loads(line)
            done += 1
        if child.wait() or done <= len(job["cases"]):
            with open(log, errors="replace") as said:
                last = said.read()[-3000:].strip()
            raise RuntimeError(f"AlpaSim has stopped after {max(0, done - 1)} of {len(job['cases'])} drives "
                               f"(exit code {child.returncode}). The end of {log}:\n{last}")
    finally:
        child.stdout.close()
        child.terminate()
        child.wait()


def _row(adapter, case: dict, told: dict, drive_s: float, warmup_s: float, folder: str, used: dict) -> dict:
    row = {**case, "drive_s": drive_s, "warmup_s": warmup_s, **used}
    if told["error"] is not None:
        return _without_drive(row, "simulation_failed", told["error"][:300])
    sc, reason, detail = evaluator.load_clip(adapter, case["clip_id"])
    if sc is None:
        return _without_drive(row, reason, detail)
    drive = os.path.join("drives", _file_name(f"{case['episode_id']}-{case['seed']}") + ".npz")
    path, actors = _in_clip(sc, case["takeover_us"], os.path.join(folder, drive))
    fault = detail = None
    if told["stopped"] is not None:
        fault = told["stopped"].get("policy_fault", "plan_failed")
        detail = told["stopped"].get("detail") or "the policy ended the drive"
    elif path[-1][0] < case["takeover_us"] + round(drive_s * 1e6):
        return _without_drive(row, "simulation_failed", f"the drive ends at {path[-1][0]}, before its time")
    return {**row, "status": "scored", "reason": None, "detail": detail,
            **score_drive(sc, case["takeover_us"], drive_s, path, actors, fault),
            "path": path, "plans": told["plans"], "plan_s": round(told["plan_s"], 4), "drive": drive,
            "log": told["log"], "alpasim": told["metrics"] or None}


def main():
    from adapters import ADAPTERS, get_adapter
    from policy_client import served
    from registry import dataset as data_of, policy as sheet_of

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default="synthetic", choices=sorted(set(ADAPTERS)))
    ap.add_argument("--clips", required=True, help="clip ids, with commas between them, or 'all'")
    ap.add_argument("--policy", required=True, help="name of its sheet in registry/policies/")
    ap.add_argument("--policy-python", help="the interpreter that has the policy's libraries")
    ap.add_argument("--policy-at", help="host:port of a policy server that runs already")
    ap.add_argument("--takeover-s", type=float, default=TAKEOVER_S, help="into the clip (%(default)s)")
    ap.add_argument("--drive-s", type=float, default=DRIVE_S, help="length of a drive (%(default)s)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--folder", required=True, help="for scenes, logs and drives.jsonl")
    ap.add_argument("--alpasim-python", help="the interpreter that has AlpaSim (ALPASIM_PYTHON)")
    ap.add_argument("--alpasim-scores", action="store_true", help="compute AlpaSim's own metrics too")
    ap.add_argument("--parallel", type=int)
    a = ap.parse_args()

    adapter, sheet = get_adapter(a.dataset), sheet_of(a.policy)
    clips = list(adapter.list_clips()) if a.clips == "all" else a.clips.split(",")
    needs, cases = settings(sheet, data_of(a.dataset)), []
    for clip in clips:
        sc, reason, detail = evaluator.load_clip(adapter, clip)
        if sc is None:
            sys.exit(f"{clip}: {evaluator.REASONS[reason]} {detail or ''}")
        takeover = max(e.t_us for e in sc.ego if e.t_us <= sc.ego[0].t_us + round(a.takeover_s * 1e6))
        key = episode_id(clip, takeover, bool(needs["cameras"]))
        cases.append({"episode_id": key, "clip_id": clip, "takeover_us": takeover, "seed": derive_seed(a.seed, key)})
    os.makedirs(a.folder, exist_ok=True)
    server = contextlib.nullcontext(a.policy_at) if a.policy_at else served(
        sheet["code"], python=a.policy_python, log=os.path.join(a.folder, "policy.log"), horizon_s=sheet["closed_loop"]["horizon_s"],
        dt_s=sheet["closed_loop"]["step_s"])
    with server as address, open(os.path.join(a.folder, "drives.jsonl"), "w") as out:
        for row in drives(adapter, cases, policy=address, folder=a.folder, drive_s=a.drive_s, python=a.alpasim_python,
                          parallel=a.parallel, alpasim_scores=a.alpasim_scores, **needs):
            print(json.dumps(row), file=out, flush=True)
            print(f"{row['clip_id']:<16.16}" + (
                f"{str(row['outcome']):<14}score {row['score']:.3f}  {row['dist_m']:6.1f} m of {row['recorded_m']:6.1f}  "
                f"at most {row['max_gap_m']:.1f} m aside" + (f"  {row['collision_track'] or row['detail'] or ''}")
                if row["status"] == "scored" else evaluator.REASONS[row["reason"]]), flush=True)


if __name__ == "__main__":
    main()
