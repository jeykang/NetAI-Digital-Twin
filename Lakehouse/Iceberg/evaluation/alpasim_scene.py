#!/usr/bin/env python3
"""Writes a clip as a scene that AlpaSim can drive in, for any dataset with an adapter.

AlpaSim takes scenes from .usdz archives, as NVIDIA's reconstruction (NuRec) writes them. Without a
renderer it reads three things from one: the recorded path of the vehicle, the boxes of the other
road users, and what the scene is called. Every dataset has those, so every clip can be driven on
tracks, whether or not anybody has reconstructed the street.

What differs from the clip (AlpaSim 0.224.0, commit ALPASIM_COMMIT):

  * The scene lies around the first pose, because AlpaSim keeps positions as 32-bit numbers. Its
    clock never starts below one second, because its times have no sign. Placement leads back.
  * It is flat. The boxes of our datasets do not say how high they stand, and AlpaSim sees no contact
    between a car on a hill and boxes at height zero.
  * The path goes on after the clip, along the route. AlpaSim makes the route that it sends to a
    policy from the recorded path. Ending it with the clip would tell every policy where the recorded
    driver stopped.
  * It has at most 16 poses a second. AlpaSim takes the speed and the acceleration at the takeover from
    the path, and smooths it over about two poses, however close they are. Argoverse 2 has 170 a second,
    each a centimetre or two off. From these it got accelerations that were wrong by 5 m/s2 in the median
    of 147 clips and by up to 28, and the vehicle began with a kick. Now they are wrong by 0.4 at most.
  * It goes on as evenly as in the clip, because AlpaSim smooths more the longer a path lasts for the
    number of its poses. With a pause before the points of the route, a drive in data with ten poses a
    second began up to 0.8 m/s too slow, because the recorded driver was about to brake.
  * It never turns back after the clip. AlpaSim refuses a path that does (turns_back), so it stops
    before that. Where the recorded driver reverses within the clip, nothing can be done about it, and
    suites.py leaves the clip out.
  * Nobody disappears for a while. Where a track has a gap, AlpaSim moves its owner in a straight
    line from one box to the next. In open loop, they are gone from 0.2 s after the one box until
    0.2 s before the next (metrics.agent_at). Before its first box and after its last one, nobody is
    there, as in open loop.

The uuid of a scene follows from its content: a rollout names it, and a scene that has changed has
another one.
"""
from __future__ import annotations

import json
import math
import uuid
import zipfile
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import numpy as np

import provenance
from scenario import ROUTE_LENGTH_M, ROUTE_POINTS, EgoState, Scenario, route_ahead

ALPASIM_COMMIT = "8f5b8941db56cf3aaaa6bfdb5f5a565ed35fc90d"     # what this was written and tried with
HEIGHT_M = 1.6                  # of every box, since no dataset here says. Nobody asks for it either
EARLIEST_US = 1_000_000
APART_US = 60_000               # between two poses of the vehicle, at least
# How far the path goes on after the clip: the route that a policy gets, and what a policy can be
# ahead of the recorded driver by the end of a drive.
ONWARD_M = 200.0
ONWARD_SPACING_M = 2.0
# The recorded driver as a policy (replay_human) plans less far ahead than this. For as long, the path
# is what has been recorded after the clip or, if there is nothing, the place where the recording ends.
PLANS_US = 5_000_000
# When a path turns back (turns_back). AlpaSim's limit is 150 degrees.
THINNED_TO_M, MAX_TURN_DEG = 0.2, 145.0


@dataclass(frozen=True)
class Placement:
    """Where a scene lies: its origin in the frame of the clip, and how much later its clock is."""
    x: float
    y: float
    later_us: int


def placement(sc: Scenario) -> Placement:
    first = min([sc.ego[0].t_us, *(track[0].t_us for track in sc.agents.values() if track)])
    return Placement(float(round(sc.ego[0].x)), float(round(sc.ego[0].y)), max(0, EARLIEST_US - first))


def policy_start_us(sc: Scenario, takeover_us: int) -> int:
    """A moment of the clip as AlpaSim counts it: from the first pose on."""
    return takeover_us - sc.ego[0].t_us


def span_us(sc: Scenario) -> Tuple[int, int]:
    """The part of a clip in which AlpaSim can drive: up to its last pose that is not later than the
    last label. A recording may go on without labels, but nobody else would be on the road then."""
    labels = sc.agent_span_us()
    return sc.ego[0].t_us, max((e.t_us for e in sc.ego if labels is None or e.t_us <= labels[1]),
                               default=sc.ego[0].t_us)


def _apart(ego: Sequence[EgoState]) -> List[EgoState]:
    """The first of these poses, and then always the next one that is APART_US later."""
    kept: List[EgoState] = []
    for e in ego:
        if not kept or e.t_us - kept[-1].t_us >= APART_US:
            kept.append(e)
    return kept


def recorded(sc: Scenario) -> List[EgoState]:
    """The poses that the scene has of the clip: the first and the last one within span_us(), and _apart() in between."""
    until = span_us(sc)[1]
    clip = [e for e in sc.ego if e.t_us <= until]
    kept = _apart(clip)
    if kept[-1].t_us < until:
        kept[max(1, len(kept) - 1):] = [next(e for e in clip if e.t_us == until)]
    return kept


def turns_back(points: Sequence[Tuple[float, float]]) -> Optional[int]:
    """The first of these points at which AlpaSim would find that the path turns back on itself, or None.

    It makes the route from points of the path that are at least THINNED_TO_M apart, and refuses the scene
    if three of them turn by more than 150 degrees (RouteGenerator). Which points it takes depends on where
    the drive begins. Here it may begin at any of them, and turn a little less, because AlpaSim rounds."""
    at = np.asarray(points, dtype=float).reshape(-1, 2)
    then = np.full(len(at), -1)                         # the next point that is far enough from each
    near = np.arange(len(at))
    for ahead in range(1, len(at)):
        near = near[near + ahead < len(at)]
        if not len(near):
            break
        far = np.hypot(*(at[near + ahead] - at[near]).T) >= THINNED_TO_M
        then[near[far]] = near[far] + ahead
        near = near[~far]
    first = np.flatnonzero(then >= 0)
    first = first[then[then[first]] >= 0]
    second, third = then[first], then[then[first]]
    a, b = at[second] - at[first], at[third] - at[second]
    back = third[(a * b).sum(axis=1) < math.cos(math.radians(MAX_TURN_DEG)) * np.hypot(*a.T) * np.hypot(*b.T)]
    return int(back.min()) if len(back) else None


def _path(sc: Scenario) -> Tuple[List[tuple], int]:
    """[(t_us, x, y, yaw)] of the vehicle, and how many of them belong to span_us(). What has been
    recorded after that is the best route there is, and the route of the dataset the next best."""
    clip = recorded(sc)
    until, n = clip[-1].t_us, len(clip)
    after = _apart([clip[-1], *(e for e in sc.ego if e.t_us > until)])[1:]
    path = [(e.t_us, e.x, e.y, e.yaw) for e in clip]
    every = max(1, (path[-1][0] - path[0][0]) // max(1, n - 1))
    close = next((i for i in range(n - 1, -1, -1) if math.dist(path[i][1:3], path[-1][1:3]) > 1.0), 0)

    def go_on(points: List[tuple]) -> bool:
        """Add these to the path, but none from where it would turn back. Were they all added?"""
        known = path[close:]                            # turns_back() does not need more of it
        back = turns_back([p[1:3] for p in known + points])
        path.extend(points if back is None else points[:max(0, back - len(known))])
        return back is None

    def onward() -> float:
        return sum(math.dist(a[1:3], b[1:3]) for a, b in zip(path[n - 1:], path[n:]))

    soon = [(e.t_us, e.x, e.y, e.yaw) for e in after if e.t_us <= until + PLANS_US]
    later = after[len(soon):] if go_on(soon) else []
    while path[-1][0] < until + PLANS_US:
        path.append((path[-1][0] + every, *path[-1][1:]))
    more, last, so_far = [], path[-1], onward()
    for e in later:
        step = math.dist(last[1:3], (e.x, e.y))
        if step >= ONWARD_SPACING_M and so_far < ONWARD_M:
            last, so_far = (last[0] + every, e.x, e.y, e.yaw), so_far + step
            more.append(last)
    go_on(more)
    if sc.route and onward() < ONWARD_M:
        spacing = ROUTE_LENGTH_M / (ROUTE_POINTS - 1)
        points = route_ahead(sc.route, *path[-1][1:3], n_points=round((ONWARD_M - onward()) / spacing) + 1)
        more, last = [], path[-1]
        for x, y in points[1:]:                         # the first one is beside the vehicle
            last = (last[0] + every, x, y, math.atan2(y - last[2], x - last[1]))
            more.append(last)
        go_on(more)
    return path, n


def write(sc: Scenario, path: str) -> str:
    """Write the scene of a clip and return its uuid."""
    at = placement(sc)

    def place(x: float, y: float) -> Tuple[float, float]:
        return round(x - at.x, 5), round(y - at.y, 5)

    def matrix(x: float, y: float, yaw: float) -> list:
        c, s = round(math.cos(yaw), 9), round(math.sin(yaw), 9)
        return [[c, -s, 0, x], [s, c, 0, y], [0, 0, 1, 0], [0, 0, 0, 1]]

    poses, n = _path(sc)
    stamps = [t + at.later_us for t, *_ in poses]
    cameras = {f"camera{i}": name for i, name in enumerate(sorted(sc.cameras))}
    recording = {
        "world_to_nre": {"matrix": matrix(0.0, 0.0, 0.0)},
        "camera_calibrations": {key: {"logical_sensor_name": name} for key, name in cameras.items()},
        "rig_trajectories": [{
            "sequence_id": sc.clip_id, "T_rig_world_timestamps_us": stamps,
            "T_rig_worlds": [matrix(*place(x, y), yaw) for _, x, y, yaw in poses],
            "cameras_frame_timestamps_us": {key: [[t - 10_000, t] for t in stamps[1:n]] for key in cameras},
            "rig_bbox": {"centroid": [sc.ego_center, 0, HEIGHT_M / 2], "rot": [0, 0, 0],
                         "dim": [sc.ego_length, sc.ego_width, HEIGHT_M]}}]}
    tracks = [(name, sorted({b.t_us: b for b in boxes}.values(), key=lambda b: b.t_us))
              for name, boxes in sc.agents.items() if boxes]
    others = {sc.clip_id: {
        "tracks_data": {
            "tracks_id": [name for name, _ in tracks],
            "tracks_label_class": [boxes[-1].label for _, boxes in tracks],
            "tracks_flags": [["CONTROLLABLE"]] * len(tracks),       # it moves, as far as it does
            "tracks_timestamps_us": [[b.t_us + at.later_us for b in boxes] for _, boxes in tracks],
            "tracks_poses": [[[*place(b.x, b.y), HEIGHT_M / 2, 0, 0, round(math.sin(b.yaw / 2), 9),
                               round(math.cos(b.yaw / 2), 9)] for b in boxes] for _, boxes in tracks]},
        "cuboidtracks_data": {"cuboids_dims": [[boxes[-1].length, boxes[-1].width, HEIGHT_M] for _, boxes in tracks]}}}
    members = {"rig_trajectories.json": json.dumps(recording, separators=(",", ":")),
               "sequence_tracks.json": json.dumps(others, separators=(",", ":"))}
    scene_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, provenance.text_hash([sc.clip_id, members])))
    members["metadata.yaml"] = json.dumps({                         # JSON is YAML too
        "scene_id": sc.clip_id, "version_string": "none", "training_date": "", "dataset_hash": "",
        "uuid": scene_uuid, "is_resumable": False, "logger": {},
        "sensors": {"camera_ids": sorted(sc.cameras), "lidar_ids": []},
        "time_range": {"start": stamps[0], "end": stamps[n - 1]}})
    with zipfile.ZipFile(path, "w") as archive:                     # not packed, as .usdz asks for
        for name in sorted(members):
            archive.writestr(zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)), members[name])
    return scene_uuid
