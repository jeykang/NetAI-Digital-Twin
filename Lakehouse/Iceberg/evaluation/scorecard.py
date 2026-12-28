#!/usr/bin/env python3
"""The scorecard of a verdict: how the two policies of a gate, or the two suites of a comparison, do in each class of clips, and the
scenes behind it.

    python scorecard.py synthetic                           # writes ../user_data/runs/gates/synthetic/scorecard.html
    python scorecard.py comparisons/synthetic-route-idm     # the same for a comparison of two suites

gate.py and compare_suites.py write it after every verdict. The page is a single file that needs no network. It shows

  * the verdict, with what makes it uncertain
  * the same comparison for every class (classes.py). A class with too few drives says so
  * every case that was compared, those first in which the candidate does worse or which the suite made hard, with what happened, to
    whom, and where the files of the drive are. DRAWN of them can be watched from above, for which the dataset has to be there

It is made of the runs and, for the drawings, of the dataset. The dataset's licence applies to it.
"""
from __future__ import annotations

import argparse
import collections
import html
import json
import math
import os
import sys
from typing import Dict, List, Optional, Sequence

import numpy as np

import classes
import closed_loop
import registry
import run_suite
import suites
from adapters import get_adapter

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "scorecard.html")
# What is set against each other: two policies on one suite, or two suites for one policy
WHO = {"gate": ("candidate", "baseline"), "comparison": ("suite", "control")}
PROGRAM = {"gates": "gate.py", "comparisons": "compare_suites.py"}          # which writes its verdicts into this folder
DRAWN = 100
STEP_S, NEAR_M = 0.5, 60.0          # between two moments of a drawing, and how far from the vehicle something is still drawn
ABOUT = ("run_id", "policy_title", "code_sha", "machine", "finished_at")


def _read(*path):
    with open(os.path.join(*path), encoding="utf-8") as fh:
        return json.load(fh)


def _near(line: list, places: np.ndarray) -> List[list]:
    """The parts of a line that come close to one of the places."""
    points = np.asarray(line, float)[:, :2]
    if len(points) < 2:
        return []
    start, along = points[:-1, None], np.diff(points, axis=0)[:, None]
    share = np.clip(((places - start) * along).sum(-1) / np.maximum((along ** 2).sum(-1), 1e-9), 0.0, 1.0)
    close = np.hypot(*np.moveaxis(places - start - share[..., None] * along, -1, 0)).min(axis=1) < NEAR_M
    parts: List[list] = []
    for k in np.flatnonzero(close):
        if not (k and close[k - 1]):
            parts.append([points[k]])
        parts[-1].append(points[k + 1])
    return parts


def drawing(sc, scene: dict, paths: dict, boxes: dict, drive_s: float) -> dict:
    """What it takes to draw a scene from above, in metres to the right of and behind the place where the policy took over, which
    looks up. `times` are seconds from there. The positions of everybody at these times follow, None for who is not near.
    `boxes` are those of the drive that lasted longest."""
    start = sc.ego_at(scene["takeover_us"])
    c, s = math.cos(start.yaw), math.sin(start.yaw)

    def at(x, y):
        dx, dy = x - start.x, y - start.y
        return [round(s * dx - c * dy, 2), round(-c * dx - s * dy, 2)]

    def pose(x, y, yaw):
        return [*at(x, y), round(-90.0 - math.degrees(yaw - start.yaw), 1)]

    ends = {scene[who]["after_s"] for who in paths} - {None}
    times = sorted({*(k * STEP_S for k in range(int(drive_s / STEP_S + 1e-9) + 1)), *ends})
    stamps = [scene["takeover_us"] + round(t * 1e6) for t in times]
    def nearest(path):
        return [min(path, key=lambda row: abs(row[0] - t)) for t in stamps]

    driven = {who: nearest(path) for who, path in paths.items()}
    moments = [row[0] for row in nearest(max(paths.values(), key=lambda path: path[-1][0]))]
    places = np.array([row[1:3] for rows in driven.values() for row in rows])
    others = {}
    for name, track in boxes.items():
        there = {box.t_us: box for box in track}
        now = [box if box and np.hypot(*(places - (box.x, box.y)).T).min() < NEAR_M else None for box in map(there.get, moments)]
        if any(now):
            others[name] = {"label": track[0].label, "size": [round(track[0].length, 2), round(track[0].width, 2)],
                            "at": [box and pose(box.x, box.y, box.yaw) for box in now]}
    return {"times": times, **{who: [pose(*row[1:]) for row in rows] for who, rows in driven.items()},
            "recorded": [at(e.x, e.y) for e in map(sc.ego_at, stamps)], "others": others,
            "edges": [[at(*point) for point in part] for edge in sc.road_edges or () for part in _near(edge, places)],
            "size": [round(sc.ego_length, 2), round(sc.ego_width, 2)], "center": round(sc.ego_center, 2)}


def _with_drawing(scene: dict, suite: dict, adapter, runs: str, rows: dict) -> dict:
    """The scene with a drawing, or with the reason why there is none."""
    cases = {who: rows[who].get((scene["episode_id"], scene[who]["seed"])) or {} for who in rows if who in scene}
    lost = [scene[who]["run"] for who in cases if not cases[who].get("path")]
    if lost:
        return {**scene, "no_drawing": f"It cannot be drawn without the files of {' and '.join(lost)}"}
    longest = max(cases, key=lambda who: cases[who]["path"][-1][0])     # one that a policy has ended is shorter
    try:
        sc = suites.verified(suite, adapter, scene["clip_id"])
        _, boxes = closed_loop._in_clip(sc, scene["takeover_us"], os.path.join(runs, scene[longest]["run"], cases[longest]["drive"]))
        labels = {who: {"label": boxes[scene[who]["partner"]][0].label} for who in cases if boxes.get(scene[who]["partner"])}
        return {**scene, **{who: {**scene[who], **labels.get(who, {})} for who in cases},
                "drawing": drawing(sc, scene, {who: case["path"] for who, case in cases.items()}, boxes, suite["drive_s"])}
    except Exception as error:              # a page without this drawing is better than none
        return {**scene, "no_drawing": f"It cannot be drawn. {type(error).__name__}: {error}"}


def _first(scenes: Sequence[dict]) -> List[int]:
    """The numbers of the scenes in the order in which they are drawn: those first in which somebody fails. Two suites take turns."""
    turns: Dict[tuple, int] = collections.Counter()
    ranks = []
    for scene in scenes:
        if "candidate" in scene:
            ranks.append((("candidate", "both", "baseline", "neither").index(scene["fails"]), 0))
        else:
            queue = ("suite" in scene, scene["fails"] == "neither")
            ranks.append((int(queue[1]), turns[queue]))
            turns[queue] += 1
    return sorted(range(len(scenes)), key=ranks.__getitem__)


def _drawn(scenes: Sequence[dict], on: Dict[str, dict], runs: str, rows: dict, drawings: int) -> List[dict]:
    """The scenes: so many of them with a drawing, and the others with the reason why they have none. `on` has the suite of each side."""
    suite = next(iter(on.values()))
    if suite["level"] == "open_loop":
        return [{**scene, "no_drawing": "Nobody has driven here: in open loop a policy only plans"} for scene in scenes]
    try:
        adapter, broken = get_adapter(suite["dataset"]), None
    except Exception as error:          # the dataset is gone, for instance
        adapter, broken = None, f"The dataset cannot be read. {type(error).__name__}: {error}"
    order, out = _first(scenes), list(scenes)
    for k in order[:drawings]:
        side = next(who for who in on if who in scenes[k])
        out[k] = {**scenes[k], "no_drawing": broken} if broken else _with_drawing(scenes[k], on[side], adapter, runs, rows)
    for k in order[drawings:]:
        out[k] = {**scenes[k], "no_drawing": f"Only {drawings} scenes are drawn. scorecard.py --drawings takes another number"}
    return out


def data(folder: str, runs: str, drawings: int = DRAWN) -> dict:
    """Everything that the page shows, from the folder of a gate or a comparison that has been decided."""
    registered, done = _read(folder, "registered.json"), _read(folder, "verdict.json")
    kind = next(kind for kind in WHO if kind in registered)
    terms, who_is_who = registered[kind], WHO[kind]
    on = {who: suites.load(terms[who if kind == "comparison" else "suite"]) for who in who_is_who}
    suite, result = on[who_is_who[0]], done["result"]
    sheet = registry.dataset(suite["dataset"])
    ran = []
    for role, run_id in done["runs"].items():
        record = os.path.join(runs, run_id, "run.json")
        ran.append({"role": role, "run_id": run_id, **{k: v for k, v in (_read(record) if os.path.exists(record) else {}).items() if k in ABOUT}})

    scenes = done["scenes"]
    if scenes:
        rows = {who: run_suite.rows_of(os.path.join(runs, done["runs"][who])) for who in who_is_who}
        for scene in scenes:
            for who in (who for who in who_is_who if who in scene):
                row = rows[who].get((scene["episode_id"], scene[who]["seed"])) or {}
                scene[who].update(run=done["runs"][who], drive=row.get("drive") and os.path.join(done["runs"][who], row["drive"]))
        scenes = _drawn(scenes, on, runs, rows, drawings)
    if kind == "gate":
        about = {"suite": suite["name"], "release": done["release"],
                 **{who: {"policy": terms[who], "title": registry.policy(terms[who])["title"]} for who in who_is_who}}
    else:
        about = {"policy": {"name": terms["policy"], "title": registry.policy(terms["policy"])["title"]},
                 **{who: {k: on[who].get(k) for k in ("name", "title", "chosen", "release")} for who in who_is_who}}
    return {
        **{k: done[k] for k in (kind, "verdict", "why", "result", "classes", "remarks", "finished_at")}, **about, "scenes": scenes,
        "measure": result and result["measure"], "question": terms["question"], "dataset": suite["dataset"],
        "level": registry.LEVELS[done["level"]], "dataset_title": sheet["title"], "licence": {k: v and str(v) for k, v in sheet["licence"].items()},
        "aspects": classes.ASPECTS, "unknown": [k for k in classes.ASPECTS if k not in {part["aspect"] for part in done["classes"]}],
        "runs": ran, "earlier": [{k: one[k] for k in ("verdict", "finished_at", "result")} for one in done["earlier"]]}


def write(folder: str, runs: str, drawings: int = DRAWN) -> str:
    """Write the page into the folder of the verdict."""
    shown = data(folder, runs, drawings)
    with open(PAGE, encoding="utf-8") as fh:
        page = fh.read()
    # "<" would end the script element early. In JSON it can be written in another way
    title = (f"{shown['gate']}: {shown['candidate']['policy']} against {shown['baseline']['policy']}" if "gate" in shown else
             f"{shown['comparison']}: {shown['suite']['name']} against {shown['control']['name']} for {shown['policy']['name']}")
    filled = {"title": html.escape(title),
              "data": json.dumps(shown, separators=(",", ":"), allow_nan=False).replace("<", "\\u003c")}
    for name, text in filled.items():
        page = page.replace("{{" + name + "}}", text)
    path = os.path.join(folder, "scorecard.html")
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(page)
    os.replace(path + ".tmp", path)
    return path


def main(arguments: Optional[Sequence[str]] = None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("verdict", help="the name of a gate that has been decided, or comparisons/ and the name of a comparison")
    ap.add_argument("--runs", default=run_suite.RUNS, help="the folder of all runs (%(default)s)")
    ap.add_argument("--drawings", type=int, default=DRAWN, help="how many scenes can be watched from above (%(default)s)")
    a = ap.parse_args(arguments)
    kind, _, name = a.verdict.rpartition("/")
    kind = kind or "gates"
    if kind not in PROGRAM:
        sys.exit(f"{a.verdict!r} is neither the name of a gate nor comparisons/ and the name of a comparison")
    folder = os.path.join(a.runs, kind, name)
    if not os.path.exists(os.path.join(folder, "verdict.json")):
        sys.exit(f"there is no verdict in {folder}: run {PROGRAM[kind]} {name} first")
    if "scenes" not in _read(folder, "verdict.json"):
        sys.exit(f"the verdict in {folder} is older than the scorecard: run {PROGRAM[kind]} {name} again. It keeps the runs that are complete")
    try:
        print(write(folder, a.runs, a.drawings))
    except (suites.SuiteError, registry.SheetError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
