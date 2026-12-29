"""The closed loop: what AlpaSim is given is what the dataset says, what comes back is scored for what
it is, and a drive that did not take place is never a result.

The tests with `alpasim` drive for real. They need ALPASIM_PYTHON, an interpreter that has AlpaSim
(evaluation/README.md); no GPU and no dataset."""
import dataclasses
import itertools
import json
import math
import os
import signal
import stat
import subprocess
import sys
import time
import zipfile

import pytest

from .contracts import LAKEHOUSE, expect

pytest.importorskip("grpc")
np = pytest.importorskip("numpy")

TAKEOVER_US, DRIVE_S = 5_000_000, 12.0          # the clips of synthetic.py start at one second


@pytest.fixture
def adapter(evaluation):
    from synthetic import SyntheticAdapter

    return SyntheticAdapter()


def _case(clip_id, seed=1, takeover_us=TAKEOVER_US):
    return {"episode_id": f"{clip_id}:tracks:{takeover_us}", "clip_id": clip_id, "takeover_us": takeover_us, "seed": seed}


def _moved(sc, x=512_345.4, y=5_401_234.6, t_us=-9_000_000):
    """The clip in map coordinates far from the origin, with a clock that starts before 0."""
    def move(item):
        return dataclasses.replace(item, t_us=item.t_us + t_us, x=item.x + x, y=item.y + y)

    def shift(line):
        return [(a + x, b + y) for a, b in line]

    return dataclasses.replace(
        sc, ego=[move(e) for e in sc.ego], agents={k: [move(b) for b in t] for k, t in sc.agents.items()},
        route=shift(sc.route), road_edges=[shift(line) for line in sc.road_edges])


# ── the scene ────────────────────────────────────────────────────────────────────────────

def _read(path):
    with zipfile.ZipFile(path) as archive:
        content = {name: json.loads(archive.read(name)) for name in archive.namelist()}
        packed = {info.compress_type for info in archive.infolist()}
    recording, = content["rig_trajectories.json"]["rig_trajectories"]
    tracks, = content["sequence_tracks.json"].values()
    return content["metadata.yaml"], recording, tracks, packed


@pytest.mark.parametrize("moved", [False, True])
def test_a_scene_says_what_the_clip_says(adapter, tmp_path, moved):
    import alpasim_scene

    sc = adapter.load("crossing-04")
    sc = _moved(sc) if moved else sc
    at = alpasim_scene.placement(sc)
    about, recording, tracks, packed = _read_scene(sc, tmp_path)
    expect(packed == {zipfile.ZIP_STORED}, "AlpaSim reads the archive in place")

    n = len(sc.ego)
    stamps, poses = recording["T_rig_world_timestamps_us"], np.array(recording["T_rig_worlds"])
    expect(stamps[:n] == [e.t_us + at.later_us for e in sc.ego] and stamps[0] >= 1_000_000, f"{stamps[:3]}")
    expect(np.abs(poses[0, :2, 3]).max() <= 0.51, f"the scene starts at {poses[0, :3, 3]}: too far for 32-bit numbers")
    expect(np.allclose(poses[:n, :2, 3] + [at.x, at.y], [(e.x, e.y) for e in sc.ego], atol=1e-5), "another path")
    turn = np.arctan2(poses[:n, 1, 0], poses[:n, 0, 0]) - [e.yaw for e in sc.ego]
    expect(np.abs(np.remainder(turn + np.pi, 2 * np.pi) - np.pi).max() < 1e-6, "another heading")
    expect(about["time_range"] == {"start": stamps[0], "end": stamps[n - 1]}, f"{about}")
    box = recording["rig_bbox"]
    expect(box["centroid"][:2] == [sc.ego_center, 0] and box["dim"][:2] == [sc.ego_length, sc.ego_width], f"{box}")

    data, sizes = tracks["tracks_data"], tracks["cuboidtracks_data"]["cuboids_dims"]
    expect(data["tracks_id"] == list(sc.agents), f"{data['tracks_id']}")
    for k, track in enumerate(sc.agents.values()):
        expect(data["tracks_timestamps_us"][k] == [b.t_us + at.later_us for b in track], "other times")
        got = np.array(data["tracks_poses"][k])
        expect(np.allclose(got[:, :2] + [at.x, at.y], [(b.x, b.y) for b in track], atol=1e-5), "another place")
        yaw = 2 * np.arctan2(got[:, 5], got[:, 6]) - [b.yaw for b in track]
        expect(np.abs(np.remainder(yaw + np.pi, 2 * np.pi) - np.pi).max() < 1e-6, "another heading")
        expect(sizes[k][:2] == [track[0].length, track[0].width]
               and data["tracks_label_class"][k] == track[0].label, "another shape")


def _read_scene(sc, folder):
    import alpasim_scene

    path = str(folder / "scene.usdz")
    scene_uuid = alpasim_scene.write(sc, path)
    found = _read(path)
    expect(found[0]["uuid"] == scene_uuid and found[0]["scene_id"] == sc.clip_id, f"{found[0]}")
    return found


def test_the_same_clip_is_the_same_scene_and_a_changed_one_is_not(adapter, tmp_path):
    import alpasim_scene

    sc, path = adapter.load("braking-02"), str(tmp_path / "scene.usdz")
    first = alpasim_scene.write(sc, path)
    with open(path, "rb") as fh:
        content = fh.read()
    time.sleep(2.1)                             # an archive could carry the time, in steps of two seconds
    expect(alpasim_scene.write(sc, path) == first and open(path, "rb").read() == content, "not reproducible")
    lead = sc.agents["lead"]
    others = {
        "a box": dataclasses.replace(sc, agents={**sc.agents, "lead": [*lead[:-1], dataclasses.replace(lead[-1], x=0.0)]}),
        "a pose": dataclasses.replace(sc, ego=[*sc.ego[:-1], dataclasses.replace(sc.ego[-1], yaw=0.5)]),
        "the vehicle": dataclasses.replace(sc, ego_width=2.0), "the route": dataclasses.replace(sc, route=None),
        "the name": dataclasses.replace(sc, clip_id="another")}
    for what, changed in others.items():
        expect(alpasim_scene.write(changed, path) != first, f"{what} has changed, the uuid has not")


def _onward(sc, folder):
    """The scene's path from the last label on: times in seconds after it, and places."""
    about, recording, _, _ = _read_scene(sc, folder)
    stamps = np.array(recording["T_rig_world_timestamps_us"])
    places = np.array(recording["T_rig_worlds"])[:, :2, 3]
    expect((np.diff(stamps) > 0).all(), "AlpaSim takes no path with two poses at the same time")
    after = stamps >= about["time_range"]["end"]
    return (stamps[after] - about["time_range"]["end"]) / 1e6, places[after], np.diff(stamps) / 1e6


def test_the_route_does_not_say_where_the_recorded_driver_stopped(adapter, tmp_path):
    """AlpaSim makes the route of the recorded path, 80 m of it. At the end of a clip there has to be
    as much ahead as anywhere else, but nothing of it in the five seconds that the recorded driver plans."""
    sc = adapter.load("standing-03")            # the driver stands behind the cars at the end
    seconds, places, steps = _onward(sc, tmp_path)
    still = places[seconds <= 5.0]
    expect(len(still) == 51 and np.abs(still - still[0]).max() < 1e-6, f"the recorded driver goes on: {still[-1] - still[0]}")
    onward = places[seconds >= 5.0]
    lengths = np.linalg.norm(np.diff(onward, axis=0), axis=1)
    expect(lengths.sum() > 190 and 2.0 <= lengths.min() and lengths.max() < 5, f"{lengths.sum():.0f} m, {lengths.min():.1f} to {lengths.max():.1f} m apart")
    turns = np.diff(np.unwrap(np.arctan2(*np.diff(onward, axis=0).T[::-1])))
    expect(np.abs(turns).max() < 0.2, f"the way turns by {np.abs(turns).max():.2f} rad after the clip")
    # AlpaSim smooths a path the more, the longer it lasts for its poses, and takes the speed at the takeover from that.
    expect(np.allclose(steps, 0.1), f"there is a pause of {steps.max()} s in the path")
    # Without a route, what has been recorded after the last label is the best guess, thinned out after five seconds.
    cut = {k: [b for b in t if b.t_us <= 5_000_000] for k, t in sc.agents.items()}
    seconds, places, steps = _onward(dataclasses.replace(sc, agents=cut, route=None), tmp_path)
    expect(np.allclose(steps, 0.1), f"there is a pause of {steps.max()} s in the path")
    for at, place in zip(seconds[:51], places):
        e = sc.ego_at(5_000_000 + round(at * 1e6))
        expect(math.dist(place, (e.x - sc.ego[0].x, e.y - sc.ego[0].y)) < 1.0, f"{at} s after the last label it is not where it was")
    rest = np.linalg.norm(np.diff(places[50:], axis=0), axis=1)
    expect(len(rest) > 3 and rest.min() >= 2.0, "standing still turns the route round")


def _drives(speed, seconds=20.0, *, step_s=0.1, noise=0.0, turn=0.0):
    """Poses of somebody who drives along x with speed(t), negative backwards."""
    from scenario import EgoState

    out, x, y = [], 0.0, 0.0
    for k in range(round(seconds / step_s) + 1):
        t = k * step_s
        out.append(EgoState(round(t * 1e6), x + noise * math.sin(37.0 * k), y + noise * math.cos(53.0 * k), turn * t,
                            speed(t) * math.cos(turn * t), speed(t) * math.sin(turn * t)))
        x, y = x + speed(t) * step_s * math.cos(turn * (t + step_s / 2)), y + speed(t) * step_s * math.sin(turn * (t + step_s / 2))
    return out


def _alone(sc, name, ego, last_s=20.0):
    """A clip on an empty road, with somebody far ahead who has labels for so long. Without a route."""
    from scenario import AgentBox

    far = [AgentBox(k * 100_000, "far", 900.0, 0.0, 0.0, 4.5, 1.9, "car") for k in range(round(last_s * 10) + 1)]
    return dataclasses.replace(sc, clip_id=name, ego=ego, agents={"far": far}, route=None, road_edges=None, meta={})


def _shaky(ego, off_m=0.01, seed=1):
    """The same drive in a recording like those of Argoverse 2: a pose every 5 to 10 ms, two at some moments, and each a little off."""
    from scenario import EgoState

    known = np.array([(e.t_us, e.x, e.y, e.yaw, e.vx, e.vy) for e in ego])
    times, steps = [int(known[0, 0])], itertools.cycle((5_000, 7_500, 0, 7_500, 5_000, 10_000))
    while times[-1] < known[-1, 0]:
        times.append(times[-1] + next(steps))
    off = np.random.default_rng(seed).normal(0.0, off_m, (len(times), 3)) * (1.0, 1.0, 0.1)
    return [EgoState(t, *(np.array([np.interp(t, known[:, 0], known[:, k]) for k in range(1, 6)]) + (*o, 0.0, 0.0)).tolist()) for t, o in zip(times, off)]


def test_a_scene_has_no_more_poses_than_alpasim_can_smooth(adapter, tmp_path):
    """The closer they are, the less it smooths them, and the more of what they are off by turns up in speed and acceleration."""
    import alpasim_scene

    shaky = _shaky(_drives(lambda t: 10.0))
    for what, ego, all_of_them in (("dense", shaky, False), ("three", shaky[:3], False), ("33 a second", _drives(lambda t: 10.0, step_s=0.03), False),
                                   *((f"every {s:.3f} s", _drives(lambda t: 10.0, step_s=s), True) for s in (1 / 15, 0.1, 0.5))):
        sc = _alone(adapter.load("lead-01"), what, ego)
        about, recording, _, _ = _read_scene(sc, tmp_path)
        stamps = np.array(recording["T_rig_world_timestamps_us"]) - 1_000_000
        there = {e.t_us: e for e in reversed(sc.ego)}           # of two at one moment, the first one
        end = alpasim_scene.span_us(sc)[1]
        n = int(np.searchsorted(stamps, end)) + 1
        expect(stamps[0] == 0 and stamps[n - 1] == end == about["time_range"]["end"] - 1_000_000, f"{what}: from {stamps[0]} to {stamps[n - 1]}")
        gaps = np.diff(stamps)
        expect(n == len(ego) if all_of_them else n == 2 if what == "three" else gaps.min() >= 60_000 and gaps.max() < 120_000, f"{what}: {gaps}")
        places = np.array(recording["T_rig_worlds"])[:n, :2, 3]
        expect(np.allclose(places, [(there[t].x - round(ego[0].x), there[t].y - round(ego[0].y)) for t in stamps[:n].tolist()], atol=2e-5), f"{what}: another path")


def _refused(points, start):
    """AlpaSim's rule for a drive that begins at one of these points (RouteGenerator, commit ALPASIM_COMMIT)."""
    kept = [points[start]]
    for p in points[start + 1:]:
        if math.dist(p, kept[-1]) >= 0.2:
            kept.append(p)
    for a, b, c in zip(kept, kept[1:], kept[2:]):
        turn = math.atan2(c[1] - b[1], c[0] - b[0]) - math.atan2(b[1] - a[1], b[0] - a[0])
        if abs(math.remainder(turn, 2 * math.pi)) > math.radians(150):
            return True
    return False


STOPS = {"never": lambda t: 8.0, "stands for a while": lambda t: 8.0 if t < 8 else 0.0 if t < 13 else 5.0,
         "rolls back a little": lambda t: 5.0 if t < 8 else 0.0 if t < 10 else -0.15 if t < 11 else 0.0 if t < 12 else 5.0,
         "rolls back": lambda t: 5.0 if t < 8 else 0.0 if t < 10 else -0.45 if t < 11 else 0.0 if t < 12 else 5.0,
         "parks backwards": lambda t: 5.0 if t < 12 else -1.0}


@pytest.mark.parametrize("name, noise, turn, back", [
    ("never", 0.0, 0.0, False), ("never", 0.02, 0.6, False), ("stands for a while", 0.0, 0.0, False),
    ("stands for a while", 0.03, 0.1, False), ("rolls back a little", 0.0, 0.0, False), ("rolls back", 0.0, 0.0, True),
    ("rolls back", 0.02, 0.3, True), ("parks backwards", 0.0, 0.0, True), ("stands for a while", 0.2, 0.0, True)])
def test_a_path_that_turns_back_is_known_before_alpasim_refuses_it(evaluation, name, noise, turn, back):
    import alpasim_scene

    points = [(e.x, e.y) for e in _drives(STOPS[name], noise=noise, turn=turn)]
    found = alpasim_scene.turns_back(points)
    expect((found is not None) == back == any(_refused(points, k) for k in range(len(points))), f"{found}")
    if back:                                    # it is the first one: until there, no drive is refused
        expect(not any(_refused(points[:found], k) for k in range(found)) and any(_refused(points[:found + 1], k) for k in range(found)), f"{found}")
    expect(alpasim_scene.turns_back(points[:2]) is None is alpasim_scene.turns_back([]), "two points turn nowhere")


@pytest.mark.parametrize("name, last_s", [("rolls back", 9.0), ("rolls back", 10.2), ("parks backwards", 11.0), ("parks backwards", 5.0)])
@pytest.mark.parametrize("route", [False, True])
def test_the_path_does_not_turn_back_after_the_clip(adapter, tmp_path, name, last_s, route):
    """The recording goes on after the last label, and the driver parks. That is no reason to lose the clip."""
    import alpasim_scene

    sc = _alone(adapter.load("lead-01"), name, _drives(STOPS[name], 40.0), last_s)
    if route:
        sc = dataclasses.replace(sc, route=[(float(x), 0.5) for x in range(-10, 400, 5)])
    farthest = max(e.x for e in sc.ego[:round(10 * (12.5 if name == "parks backwards" else 11))])
    seconds, places, steps = _onward(sc, tmp_path)
    expect(np.allclose(steps, 0.1) and seconds[-1] >= 5.0, f"up to {seconds[-1]} s after the clip, with a pause of {steps.max()} s")
    expect(alpasim_scene.turns_back(places) is None, "it turns back")
    # As far as the driver went, less what it is thinned out by: AlpaSim's 0.2 m, and 2 m from five seconds after the clip on.
    end, thinned = places[-1][0], 0.21 if last_s > 5.0 else 2.01
    expect(end > farthest + 150 if route else -1e-6 < farthest - end < thinned, f"it ends at {end}, the driver turned at {farthest}")


def test_a_clip_that_is_too_short_is_not_driven(adapter):
    import closed_loop

    sc = adapter.load("lead-02")                # poses and boxes from 1.0 to 21.0 s
    cut = {k: [b for b in t if b.t_us <= 16_900_000] for k, t in sc.agents.items()}
    late = {k: [b for b in t if b.t_us >= 3_300_000] for k, t in sc.agents.items()}
    for what, scene, takeover, warmup_s, drive_s, fits in (
            ("all of it", sc, 5_000_000, 3.9, 15.9, True),
            ("nothing before the warm-up", sc, 5_000_000, 4.0, 12.0, False),
            ("no pose after the end", sc, 5_000_000, 2.0, 16.0, False),
            ("no boxes at the end", dataclasses.replace(sc, agents=cut), 5_000_000, 2.0, 12.0, False),
            ("no boxes at the start", dataclasses.replace(sc, agents=late), 5_000_000, 2.0, 12.0, False),
            ("no boxes at all", dataclasses.replace(sc, agents={}), 5_000_000, 2.0, 12.0, False)):
        why = closed_loop.not_covered(scene, takeover, warmup_s, drive_s)
        expect((why is None) == fits, f"{what}: {why}")


# ── what a drive is worth ────────────────────────────────────────────────────────────────

def _path(sc, place):
    """[t_us, x, y, yaw] every 0.1 s from the takeover on, from place(seconds) -> (along, aside) on
    the straight road of the clip."""
    e = sc.ego_at(TAKEOVER_US)
    c, s = math.cos(e.yaw), math.sin(e.yaw)
    spots = [place(k / 10) for k in range(round(DRIVE_S * 10) + 1)]
    out, yaw = [], e.yaw
    for k, (a, b) in enumerate(spots):
        ahead = spots[min(k + 1, len(spots) - 1)]
        if math.dist(ahead, (a, b)) > 1e-6:
            yaw = e.yaw + math.atan2(ahead[1] - b, ahead[0] - a)
        out.append([TAKEOVER_US + 100_000 * k, e.x + c * a - s * b, e.y + s * a + c * b, yaw])
    return out


def _speed(sc):
    e = sc.ego_at(TAKEOVER_US)
    return math.hypot(e.vx, e.vy)


def test_the_recorded_drive_is_clean_and_worth_everything(adapter):
    import closed_loop

    for clip in adapter.list_clips()[::5]:
        sc = adapter.load(clip)
        path = [[e.t_us, e.x, e.y, e.yaw] for e in sc.ego if TAKEOVER_US <= e.t_us <= TAKEOVER_US + 12_000_000]
        got = closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, path)
        expect(got["outcome"] == "clean" and got["failed"] is False and got["score"] >= 1 - 1e-9, f"{clip}: {got}")
        expect(got["progress"] == 1.0 and got["max_gap_m"] == 0.0 and got["end_us"] == 17_000_000
               and got["dist_m"] == got["recorded_m"], f"{clip}: {got}")


def test_a_drive_ends_at_what_goes_wrong_first(adapter):
    import closed_loop

    sc = adapter.load("standing-05")
    v = _speed(sc)
    standing = min(b.t_us for b in sc.agents["standing-0"])
    box, e = next(b for b in sc.agents["standing-0"] if b.t_us == standing), sc.ego_at(TAKEOVER_US)
    gap = math.dist((box.x, box.y), (e.x, e.y)) - box.length / 2 - sc.ego_center - sc.ego_length / 2
    there = 0.1 * math.ceil(10 * gap / v)

    def on(t):                                  # straight on, into the standing car
        return v * t, 0.0

    def aside(t):                               # after two seconds to the left, 0.5 m a second
        return v * t, max(0.0, 0.5 * (t - 2.0))

    def score(place, **more):
        return closed_loop.score_drive(more.pop("scene", sc), TAKEOVER_US, DRIVE_S, _path(sc, place), **more)

    hit = score(on)
    expect((hit["outcome"], hit["failed"], hit["score"], hit["collision_track"]) == ("collision", True, 0.0, "standing-0"), f"{hit}")
    expect(hit["end_us"] == TAKEOVER_US + round(there * 1e6) and abs(hit["dist_m"] - v * there) < 0.01, f"{hit}, not after {there} s")

    # The left edge is 6 m from the middle of the lane, the vehicle 2.12 m wide and turned a little.
    empty = dataclasses.replace(sc, agents={"far": [dataclasses.replace(b, x=b.x + 5000) for b in sc.agents["standing-0"]]})
    left = score(aside, scene=empty)
    expect(left["outcome"] == "off-road" and left["collision_track"] is None and left["failed"] and left["score"] == 0, f"{left}")
    turned = math.atan2(0.5, v)
    reach = sc.ego_width / 2 * math.cos(turned) + (sc.ego_center + sc.ego_length / 2) * math.sin(turned)
    expect(0 <= (left["end_us"] - TAKEOVER_US) / 1e6 - (2.0 + (6.0 - reach) / 0.5) <= 0.1 + 1e-6, f"{left} {reach}")
    nobody_knows = score(aside, scene=dataclasses.replace(empty, road_edges=None))
    expect(nobody_knows["outcome"] is None and nobody_knows["failed"] is False and nobody_knows["score"] > 0.9, f"{nobody_knows}")
    both = score(lambda t: (v * t, 0.0 if t < there + 1 else 1.0 * (t - there - 1)))
    expect(both["outcome"] == "collision", f"{both}")

    # A policy that gave up is charged with that, unless something has happened before.
    path = _path(sc, on)
    for steps, outcome in ((20, "policy-fault"), (len(path), "collision")):
        got = closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, path[:steps], fault="no_plan")
        expect((got["outcome"], got["fault"], got["score"]) == (outcome, "no_plan", 0.0), f"{steps}: {got}")
    at_once = closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, path[:1], fault="plan_failed")
    expect(at_once["outcome"] == "policy-fault" and at_once["dist_m"] == 0 and at_once["end_us"] == TAKEOVER_US, f"{at_once}")


def test_who_runs_into_a_vehicle_that_waits_for_it_ends_no_drive(adapter):
    """The others do not react. The recorded driver was gone when they came, and so they drive through whoever lets them pass."""
    import closed_loop
    from scenario import AgentBox

    sc = adapter.load("standing-05")
    v, e = _speed(sc), sc.ego_at(TAKEOVER_US)
    c, s, stands_at = math.cos(e.yaw), math.sin(e.yaw), 3.0 * v / 2         # it brakes evenly for three seconds

    def boxes(when):                            # a cyclist from the left, at 4 m/s, a metre behind the front bumper
        for k in range(round((DRIVE_S + 4) * 10)):
            ahead, left = stands_at + sc.ego_center + sc.ego_length / 2 - 1.0, 4.0 * (when - (k / 10 - 2))
            yield AgentBox(TAKEOVER_US - 2_000_000 + k * 100_000, "cyclist", e.x + c * ahead - s * left, e.y + s * ahead + c * left,
                           e.yaw - math.pi / 2, 1.8, 0.6, "bicycle")

    def score(way, when):
        scene = dataclasses.replace(sc, agents={"cyclist": list(boxes(when))})
        return closed_loop.score_drive(scene, TAKEOVER_US, DRIVE_S, _path(sc, lambda t: (way(t), 0.0)))

    def waits(t):                               # and drives on after eight seconds
        return v * min(t, 3.0) - v / 6 * min(t, 3.0) ** 2 + max(0.0, t - 8.0) ** 2 / 2

    got = score(waits, 5.5)
    expect(got["outcome"] == "clean" and not got["failed"] and got["ttc"] == 1.0 and got["score"] > 0.6, f"it waits for the cyclist: {got}")
    late = score(waits, 3.6)
    expect(late["outcome"] == "clean" and late["ttc"] < 1.0, f"it stops just before the cyclist is there: {late}")
    rolls = score(lambda t: waits(min(t, 3.0)) + 0.3 * max(0.0, t - 3.0), 5.5)
    expect(rolls["outcome"] == "collision" and rolls["collision_track"] == "cyclist", f"it rolls on into the way of the cyclist: {rolls}")
    through = score(lambda t: v * t, 3.0 / 2)
    expect(through["outcome"] == "collision", f"it does not brake: {through}")


def test_standing_still_is_a_failure_only_where_the_recorded_driver_drove(adapter):
    import closed_loop

    sc = adapter.load("standing-05")
    recorded = closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, _path(sc, lambda t: (0.0, 0.0)))
    expect(recorded["outcome"] == "no-progress" and recorded["failed"] and recorded["progress"] == 0, f"{recorded}")
    for part, outcome in ((0.19, "no-progress"), (0.21, "clean")):
        way = part * recorded["recorded_m"]
        got = closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, _path(sc, lambda t: (way * t / DRIVE_S, 0.0)))
        expect(got["outcome"] == outcome and abs(got["progress"] - part) < 1e-3, f"{got}")
    e = sc.ego_at(TAKEOVER_US)
    waits = dataclasses.replace(sc, ego=[dataclasses.replace(e, t_us=q.t_us, vx=0.0, vy=0.0, ax=0.0, ay=0.0) for q in sc.ego])
    got = closed_loop.score_drive(waits, TAKEOVER_US, DRIVE_S, _path(sc, lambda t: (0.0, 0.0)))
    expect(got["outcome"] == "clean" and got["score"] == 1.0 and got["progress"] is None, f"{got}")
    creeps = [[t, x, y, yaw] for t, x, y, yaw in _path(sc, lambda t: (4.0 * t / DRIVE_S, 0.0))]
    rolls = dataclasses.replace(sc, ego=[q for q in waits.ego if q.t_us < TAKEOVER_US] + [
        dataclasses.replace(e, t_us=t, x=x, y=y) for t, x, y, _ in creeps])
    got = closed_loop.score_drive(rolls, TAKEOVER_US, DRIVE_S, _path(sc, lambda t: (0.0, 0.0)))
    expect(got["outcome"] == "clean" and got["progress"] == 0 and got["ep"] == 0, f"{got}")


def test_the_score_of_a_drive_counts_progress_comfort_and_distance(adapter):
    import closed_loop
    import metrics

    sc = adapter.load("lead-04")
    v = _speed(sc)
    half = closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, _path(sc, lambda t: (v * t - 0.25 * t * t if t < 6 else v * 6 - 9 + (v - 3) * (t - 6), 0.0)))
    expect(half["outcome"] == "clean" and 0.5 < half["ep"] < 1 and half["ep"] == pytest.approx(half["progress"], abs=1e-4), f"{half}")
    expect(half["score"] == pytest.approx((5 * half["ttc"] + 5 * half["ep"] + 2 * half["hc"] + 2 * half["ec"]) / 14), f"{half}")
    # Braking hard in the second of three windows costs comfort there, as much as in open loop, and
    # nowhere else.
    path = _path(sc, lambda t: (
        v * t if t < 5 else v * 5 + (v * (t - 5) - 4 * (t - 5) ** 2 if t < 6 else v - 4 + (v - 8) * (t - 6)), 0.0))
    jerky, poses = closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, path), [metrics.Pose(*p) for p in path]
    there = metrics.history_comfort(poses[45:81:5], poses[20:41])
    expect(there < 1 and jerky["hc"] == pytest.approx((2 + there) / 3) and jerky["ttc"] == 1.0, f"{there} {jerky}")
    # A policy may brake as hard as the recorded driver did just before it took over.
    e = sc.ego_at(TAKEOVER_US)
    path = _path(sc, lambda t: (v * t - 2.5 * t * t if t < 2 else 2 * v - 10 + (v - 10) * (t - 2), 0.0))
    braked = dataclasses.replace(sc, ego=[q if q.t_us >= TAKEOVER_US else dataclasses.replace(
        q, x=e.x - (v * s + 2.5 * s * s) * math.cos(e.yaw), y=e.y - (v * s + 2.5 * s * s) * math.sin(e.yaw))
        for q in sc.ego for s in ((TAKEOVER_US - q.t_us) / 1e6,)])
    first, second = (closed_loop.score_drive(scene, TAKEOVER_US, DRIVE_S, path)["hc"] for scene in (braked, sc))
    expect(first == 1.0 and second < 1.0, f"{first} {second}")
    # Among these boxes, not the recorded ones, it brakes late for a car at half its speed: half a
    # second later it would have hit it.
    closing = v / 2
    gap = closing * 5 + closing ** 2 / 8 + 0.8 + sc.ego_center + sc.ego_length / 2 + sc.agents["lead"][0].length / 2
    slow = {"slow": [dataclasses.replace(b, x=e.x + (gap + v / 2 * s) * math.cos(e.yaw), y=e.y + (gap + v / 2 * s) * math.sin(e.yaw))
                     for b in sc.agents["lead"] for s in ((b.t_us - TAKEOVER_US) / 1e6,)]}
    path = _path(sc, lambda t: (v * t - 2 * max(0.0, min(t - 5, closing / 4)) ** 2 - closing * max(0.0, t - 5 - closing / 4), 0.0))
    near, far = (closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, path, boxes) for boxes in (slow, None))
    expect(near["outcome"] == "clean" and near["ttc"] == pytest.approx(2 / 3) and far["ttc"] == 1.0, f"{near} {far}")
    expect(near["score"] == pytest.approx(far["score"] - 5 / 14 / 3), f"{near} {far}")


def test_what_a_policy_needs_comes_from_its_sheet(evaluation):
    import closed_loop
    import registry

    sheet, data = registry.policy("route_idm"), registry.dataset("synthetic")
    expect(closed_loop.settings(sheet, data) == {"warmup_s": 2.0, "cameras": (), "camera_set": None, "send_recording": False}, "not the usual")
    expect(closed_loop.settings(registry.policy("replay_human"), data)["send_recording"], "it needs the recording")
    for name, cameras, its_own in (("image_follower", ("camera_front",), None), ("image_follower_nuplan", ("cam_f0",), "nuplan")):
        got = closed_loop.settings(registry.policy(name), data)
        expect((got["cameras"], got["camera_set"]) == (cameras, its_own), f"{name}: {got}")
    camera = {"looks": "front", "view_deg": 90, "every_s": 0.5}
    for n, warmup_s in ((1, 2.0), (5, 2.0), (6, 2.5), (8, 3.5)):
        eyes = {**sheet, "needs": {**sheet["needs"], "cameras": {"a": {**camera, "images": n}, "b": {**camera, "images": 1}}}}
        got = closed_loop.settings(eyes, data)
        expect(got["cameras"] == ("a", "b") and got["warmup_s"] == warmup_s, f"{n} images: {got}")


# ── the program on the other side ────────────────────────────────────────────────────────

@pytest.fixture
def simulator(adapter, tmp_path, monkeypatch):
    """simulator(lines, status) -> an interpreter that prints these lines instead of driving."""
    import closed_loop

    def make(lines, status=0):
        path = tmp_path / "python"
        path.write_text("#!/bin/sh\necho 'it says why' >&2\ncat <<'END'\n" + "".join(json.dumps(x) + "\n" for x in lines)
                        + f"END\nexit {status}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("ALPASIM_PYTHON", str(path))
        return lambda cases, **more: closed_loop.drives(adapter, cases, folder=str(tmp_path / "run"), **{
            "policy": "127.0.0.1:1", **more})

    return make


READY = {"ready": True, "simulator_version": "s", "renderer_version": None, "policy_version": "p"}


@pytest.mark.parametrize("lines, status", [([], 0), ([], 1), ([READY], 0), ([READY], 3)])
def test_a_simulator_that_stops_is_not_a_result(simulator, lines, status):
    with pytest.raises(RuntimeError, match="it says why"):
        list(simulator(lines, status)([_case("lead-01")]))


def test_a_drive_that_failed_in_the_simulator_says_nothing_about_the_policy(simulator, ask_nobody):
    import evaluator

    lines = [READY, {"case": 0, "error": "a wheel came off"}]
    row, = simulator(lines)([_case("lead-01")], policy=ask_nobody)
    expect(row["status"] == "dropped" and row["reason"] == "simulation_failed" and "wheel" in row["detail"]
           and "score" not in row and "failed" not in row, f"{row}")
    expect("simulation_failed" not in evaluator.POLICY_FAULTS, "it counts against the policy")
    # When it is the policy server that has gone, every other drive would fail in the same way.
    with pytest.raises(RuntimeError, match="policy server at 127.0.0.1:1 no longer answers"):
        list(simulator(lines)([_case("lead-01")]))


@pytest.fixture
def ask_nobody(evaluation):
    """The address of a server that answers."""
    import policies
    import policy_server

    server, address = policy_server.serve(policy_server.PolicyServer(policies.Stationary(), 4.0, 0.1))
    yield address
    server.stop(0)


def test_cases_without_a_drive_have_a_reason(simulator, adapter):
    """They never get as far as the simulator."""
    cases = [_case("no-such-clip"), _case("lead-01", takeover_us=2_000_000), _case("lead-02", takeover_us=9_500_000)]
    rows = list(simulator([], 1)(cases))
    expect([(r["episode_id"], r["status"]) for r in rows] == [(c["episode_id"], "dropped") for c in cases], f"{rows}")
    expect([r["reason"] for r in rows] == ["no_data", "not_covered", "not_covered"], f"{rows}")
    row, = simulator([], 1)([_case("lead-01")], cameras=("camera_rear",))
    expect(row["reason"] == "no_images", f"{row}")


def test_the_renderer_draws_what_the_camera_of_the_recording_has_seen(adapter):
    """AlpaSim gives it the pose of the camera and of everybody else, in the frame of the scene."""
    cv2 = pytest.importorskip("cv2")
    import alpasim_scene
    import protocol as wire
    import stand_in
    from frames import Frame, heading, turned

    for clip, t in (("bend-04", 12_000_000), ("standing-02", 11_000_000)):
        sc = adapter.load(clip)
        at, e, camera = alpasim_scene.placement(sc), sc.ego_at(t), sc.cameras["camera_front"]
        vehicle = Frame((e.x - at.x, e.y - at.y, 0.0), heading(e.yaw))
        request = wire.sensors.RGBRenderRequest(
            scene_id=clip, resolution_w=640, resolution_h=360, image_format=wire.sensors.ImageFormat.PNG,
            camera_intrinsics=wire.camera_message(camera).intrinsics)
        request.sensor_pose.end_pose.CopyFrom(wire.pose(
            vehicle.out(camera.position)[0], turned(vehicle.attitude, camera.rotation)))
        for track, boxes in sc.agents.items():
            b = next(b for b in boxes if b.t_us == t)
            actor = request.dynamic_objects.add(track_id=track)
            actor.pose_pair.end_pose.CopyFrom(wire.pose((b.x - at.x, b.y - at.y, 0.8), heading(b.yaw)))
        want = adapter.sensor_reader(clip, t).frames("camera_front", [t])[0]
        servicer = stand_in.renderer(adapter)
        data = servicer.render_rgb(request, None).image_bytes
        got = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)[:, :, ::-1]
        differ = (got != want).any(2).mean()
        expect(data[:4] == b"\x89PNG" and got.shape == want.shape and differ < 1e-3, f"{clip}: {differ:.2%} of the pixels differ")
        request.image_format, request.resolution_w, request.resolution_h = wire.sensors.ImageFormat.JPEG, 320, 180
        data = servicer.render_rgb(request, None).image_bytes
        small = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)[:, :, ::-1]
        apart = np.abs(small.astype(int) - cv2.resize(want, (320, 180), interpolation=cv2.INTER_AREA)).mean()
        expect(data[:2] == b"\xff\xd8" and small.shape == (180, 320, 3) and apart < 1.5, f"{clip}: {apart:.1f} apart")


# ── with AlpaSim ─────────────────────────────────────────────────────────────────────────

@pytest.fixture
def alpasim(adapter, tmp_path):
    """alpasim(code, cases) -> the rows, driven by the policy with this code."""
    import closed_loop
    from policy_client import served

    if not os.environ.get("ALPASIM_PYTHON"):
        pytest.skip("ALPASIM_PYTHON is not set")

    def drive(code, cases, adapter=adapter, **more):
        with served(code, environment={"PYTHONPATH": str(tmp_path)}, log=str(tmp_path / "policy.log")) as address:
            rows = list(closed_loop.drives(adapter, cases, policy=address, folder=str(tmp_path), **more))
        expect(sorted(r["episode_id"] for r in rows) == sorted(c["episode_id"] for c in cases), f"{len(rows)} rows")
        lost = [r for r in rows if r["status"] != "scored"]
        expect(not lost, f"{lost}")
        return {r["episode_id"].split(":")[0]: r for r in rows} if len(set(r["clip_id"] for r in rows)) == len(rows) else rows

    return drive


def test_the_recorded_driver_gets_through_every_situation(alpasim, adapter, tmp_path):
    import closed_loop

    clips = ["lead-03", "braking-01", "standing-02", "crossing-01", "bend-01", "bend-02"]
    rows = alpasim("policies:ReplayHuman", [_case(c) for c in clips], send_recording=True)
    for clip, row in rows.items():
        sc = adapter.load(clip)
        expect(row["outcome"] == "clean" and row["score"] > 0.995 and row["max_gap_m"] < 0.2, f"{clip}: {row['score']}, {row['max_gap_m']} m")
        expect(row["plans"] == 120 and [p[0] for p in row["path"]] == list(range(5_000_000, 17_000_001, 100_000)), f"{clip}: {row['plans']}")
        e = sc.ego_at(TAKEOVER_US)
        expect(math.dist(row["path"][0][1:3], (e.x, e.y)) < 2e-3, f"{clip}: it starts at {row['path'][0]}, not at {e}")
        path, boxes = closed_loop._in_clip(sc, TAKEOVER_US, str(tmp_path / row["drive"]))
        expect(path == row["path"] and set(boxes) == set(sc.agents), f"{clip}: {set(boxes)}")
        for track, there in boxes.items():
            real = {b.t_us: b for b in sc.agents[track]}
            apart = max(math.dist((b.x, b.y), (real[b.t_us].x, real[b.t_us].y)) for b in there)
            turned = max(abs(math.remainder(b.yaw - real[b.t_us].yaw, 2 * math.pi)) for b in there)
            expect(len(there) > 120 and apart < 1e-3 and turned < 1e-3, f"{clip}: {track} is {apart} m, {turned} rad off")
        again = closed_loop.score_drive(sc, TAKEOVER_US, DRIVE_S, row["path"])
        expect(all(again[k] == row[k] for k in again), f"{clip}: a stored drive has another score: {again}")


def test_the_controller_is_the_one_that_alpasim_chooses_itself(evaluation, tmp_path):
    """Its server takes another one if it is not told. Its own command always tells it."""
    import alpasim_drive

    if not os.environ.get("ALPASIM_PYTHON"):
        pytest.skip("ALPASIM_PYTHON is not set")
    (tmp_path / "ours.yaml").write_text(json.dumps(alpasim_drive.CONTROLLER_CONFIG))
    (tmp_path / "read.py").write_text("""
import dataclasses, json, os, sys
import alpasim_controller
from alpasim_controller.mpc_controller import ControllerConfig
from alpasim_utils.yaml_utils import typed_parse_config
from omegaconf import OmegaConf
theirs = os.path.join(os.path.dirname(alpasim_controller.__file__), "../../wizard/configs/controller/default.yaml")
print(json.dumps([dataclasses.asdict(OmegaConf.to_object(typed_parse_config(path, ControllerConfig))) for path in (sys.argv[1], theirs)]))
""")
    told = subprocess.run([os.environ["ALPASIM_PYTHON"], str(tmp_path / "read.py"), str(tmp_path / "ours.yaml")], capture_output=True, text=True)
    expect(told.returncode == 0, told.stderr)
    ours, theirs = json.loads(told.stdout.splitlines()[-1])
    expect(ours == theirs and ours["mpc_implementation"] == "nonlinear", f"{ours} {theirs}")


class _Clips:
    """An adapter for clips that a test has made up."""
    name = "synthetic"

    def __init__(self, *clips):
        self.clips = {sc.clip_id: sc for sc in clips}

    def load(self, clip_id):
        return self.clips[clip_id]


def test_a_drive_begins_as_fast_as_the_recorded_one(alpasim, adapter):
    """AlpaSim takes the speed from a smoothed path. When the scene ended with a pause, it was up to 0.8 m/s too low."""
    for clip, takeover_us in (("crossing-02", 5_500_000), ("bend-09", 7_900_000), ("crossing-09", 7_900_000)):
        sc = adapter.load(clip)
        row, = alpasim("policies:ConstantVelocity", [_case(clip, takeover_us=takeover_us)]).values()
        now, soon = sc.ego_at(takeover_us), sc.ego_at(takeover_us + 100_000)
        ours, recorded = math.dist(*(p[1:3] for p in row["path"][:2])) / 0.1, math.dist((now.x, now.y), (soon.x, soon.y)) / 0.1
        expect(abs(ours - recorded) < 0.05, f"{clip}: {ours} m/s in the first tenth of a second, not {recorded}")


def test_a_dense_and_shaky_recording_gives_the_vehicle_no_kick(alpasim, adapter):
    """AlpaSim takes speed and acceleration at the takeover from the path. From the poses of Argoverse 2 as they are, it got up to
    28 m/s2, the vehicle swerved by half a metre, and constant velocity drove at another speed than the recorded driver."""
    clips = _Clips(*(_alone(adapter.load("lead-01"), f"shaky-{k}", _shaky(_drives(lambda t: 10.0), seed=k)) for k in range(4)))
    for policy, more in (("ReplayHuman", {"send_recording": True}), ("ConstantVelocity", {})):
        for name, row in alpasim(f"policies:{policy}", [_case(name) for name in clips.clips], clips, **more).items():
            path = np.array(row["path"])
            speeds = np.linalg.norm(np.diff(path[:, 1:3], axis=0), axis=1) / 0.1
            expect(np.abs(speeds - 10.0).max() < 0.3 and np.abs(path[:, 2]).max() < 0.3, f"{policy}, {name}: {speeds.min():.2f} to {speeds.max():.2f} m/s, {np.abs(path[:, 2]).max():.2f} m aside")


def test_the_recorded_driver_can_stop_and_drive_off_again(alpasim, adapter):
    """With one of AlpaSim's controllers, the vehicle stands forever once it has braked to a stop."""
    speeds = {"at a light": lambda t: max(0.0, 8.0 - 2.0 * max(0.0, t - 5.0)) if t < 12 else min(8.0, 1.5 * (t - 12)),
              "already there": lambda t: 0.0 if t < 10 else min(8.0, 1.5 * (t - 10)),
              "at the end": lambda t: 0.0 if t < 14 else 1.0 * (t - 14)}
    clips = _Clips(*(_alone(adapter.load("lead-01"), name, _drives(speed)) for name, speed in speeds.items()))
    rows = alpasim("policies:ReplayHuman", [_case(name) for name in speeds], clips, send_recording=True)
    for name, row in rows.items():
        sc = clips.load(name)
        far = sc.ego_at(17_000_000).x - sc.ego_at(TAKEOVER_US).x
        expect(not row["failed"] and row["max_gap_m"] < 0.5 and abs(row["path"][-1][1] - row["path"][0][1] - far) < 0.5,
               f"{name}: {row['outcome']}, {row['path'][-1][1] - row['path'][0][1]} of {far} m, {row['max_gap_m']} m off")


def test_alpasim_refuses_a_path_that_turns_back_but_not_for_what_comes_after_the_clip(alpasim, adapter):
    """The first is why suites.py leaves such clips out, and may be over with another version of AlpaSim."""
    import closed_loop

    lead = adapter.load("lead-01")
    parks = _Clips(_alone(lead, "after it", _drives(STOPS["parks backwards"], 40.0), 11.9), _alone(lead, "in it", _drives(STOPS["rolls back"])))
    row, = alpasim("policies:ReplayHuman", [_case("after it", takeover_us=3_800_000)], parks, drive_s=8.0, send_recording=True).values()
    expect(not row["failed"] and row["max_gap_m"] < 0.5, f"{row['outcome']}, {row['max_gap_m']} m off")
    with pytest.raises(AssertionError, match="folds back on itself"):
        alpasim("policies:ReplayHuman", [_case("in it")], parks, send_recording=True)
    expect(closed_loop.not_covered(parks.load("in it"), TAKEOVER_US, 2.0, DRIVE_S) is None, "it was left out for something else")


def test_a_plan_that_stops_too_soon_becomes_one_that_a_vehicle_can_follow(evaluation):
    from alpasim_drive import as_late_as_possible

    t = np.arange(41) / 10

    def plan(way, bend=False):
        way = way + 0.0 * t
        return np.stack([t, 20 * np.sin(way / 20), 20 * (1 - np.cos(way / 20)), way / 20] if bend else [t, way, 0 * t, 0 * t], 1)

    def braked(speed, most):
        until = np.minimum(t, speed / most)
        return speed * until - most * until ** 2 / 2

    for name, way, speed in (("as fast as now", 12 * t, 12.0), ("faster", 60 * t, 5.0), ("brakes with 7.9 m/s2", braked(12.0, 7.9), 12.0),
                             ("stands", 0 * t, 0.0), ("starts", 1.5 * t ** 2, 0.0), ("stops soon", np.minimum(12 * t, 9.5), 12.0)):
        expect(as_late_as_possible(plan(way), speed) is None, f"{name}: a vehicle can do this")
    for name, way in (("stands at once", 0 * t), ("drives back", -5 * t), ("stops too soon", np.minimum(12 * t, 6.0)),
                      ("crawls on", np.minimum(12 * t, 4 + t)), ("drives on later", np.maximum(braked(12.0, 30.0), 9 * (t - 2)))):
        possible = np.maximum(way, braked(12.0, 8.0))[:21]
        for bend in (False, True):
            got = as_late_as_possible(plan(way, bend), 12.0)
            on = np.minimum(possible, max(way.max(), 0.0))          # the plan has a path up to here, and then it goes straight on
            want = plan(np.append(on, 0 * t[21:]), bend)[:21]
            want[:, 1:3] += (possible - on)[:, None] * np.stack([np.cos(want[-1, 3]), np.sin(want[-1, 3])])
            expect(np.abs(got - want).max() < 0.02, f"{name}, {'in a bend' if bend else 'straight'}:\n{got[::5]}\n{want[::5]}")
    was = np.array([[-0.2, 3.0, 5.0, 1.0], [-0.1, 6.0, 8.0, 1.0]])
    expect(np.array_equal(as_late_as_possible(np.vstack([was, plan(0 * t)]), 12.0), as_late_as_possible(plan(0 * t), 12.0)), "what is over still counts")


def test_who_wants_to_stand_at_once_brakes_as_hard_as_it_can(alpasim, adapter):
    """No vehicle can follow such a plan. In AlpaSim's own controller, it drove on as if nobody had asked it to brake, or turned away."""
    clips = [_alone(adapter.load("lead-01"), f"at-{speed}", _drives(lambda t, speed=speed: float(speed))) for speed in (9, 12, 25)]
    rows = alpasim("policies:Stationary", [_case(sc.clip_id) for sc in clips], _Clips(*clips))
    for sc in clips:
        path, speed = rows[sc.clip_id]["path"], sc.ego[0].vx
        way, aside = path[-1][1] - path[0][1], max(abs(p[2] - path[0][2]) for p in path)
        expect(rows[sc.clip_id]["outcome"] == "no-progress" and path[-1][1] - path[-6][1] < 0.02 and aside < 0.02
               and speed ** 2 / (2 * 9.0) < way < speed ** 2 / (2 * 8.0) + 0.2 * speed, f"{sc.clip_id}: {rows[sc.clip_id]['outcome']}, {way} m, {aside} m to the side")


def test_a_vehicle_that_does_not_follow_the_plans_says_nothing_about_the_policy(adapter, tmp_path, monkeypatch):
    """If the solver finds no control, the vehicle goes on with the one that it has. Nobody must be blamed for what comes of it."""
    import closed_loop
    from policy_client import served

    if not os.environ.get("ALPASIM_PYTHON"):
        pytest.skip("ALPASIM_PYTHON is not set")
    program = (LAKEHOUSE / "evaluation" / "alpasim_drive.py").read_text()
    expect(program.count("\nITERATIONS = 300\n") == 1, "it is set in another way")
    (tmp_path / "alpasim_drive.py").write_text(program.replace("\nITERATIONS = 300\n", "\nITERATIONS = 3\n"))
    monkeypatch.setattr(closed_loop, "HERE", str(tmp_path))
    with served("policies:ConstantVelocity", log=str(tmp_path / "policy.log")) as address:
        row, = closed_loop.drives(adapter, [_case("lead-03")], policy=address, folder=str(tmp_path / "drives"))
    expect((row["status"], row["reason"]) == ("dropped", "simulation_failed") and "no control in 1" in row["detail"], f"{row}")


def test_who_follows_a_route_stops_where_it_ends(alpasim, adapter):
    """Without a route in the dataset it is the recorded path, which ends with the clip. A policy that is faster gets there
    before the drive is over, and AlpaSim has no point of the route for it any more."""
    slow, parks = (_alone(adapter.load("lead-01"), name, _drives(speed)) for name, speed in (
        ("slow", lambda t: 3.0), ("parks", lambda t: max(0.0, 6.0 - 1.0 * max(0.0, t - 5.0)))))
    rows = alpasim("policies:RouteIDM", [_case("slow"), _case("parks")], _Clips(slow, parks))
    for sc in (slow, parks):
        row, end = rows[sc.clip_id], sc.ego[-1].x
        reached, before = row["path"][-1][1], row["path"][-6][1]
        expect(not row["failed"] and abs(reached - before) < 0.02 and -0.5 < reached - end < 2.5,
               f"{sc.clip_id}: {row['outcome']} {row['fault']}, stands at {reached} m, {reached - before} m in the last half second; the way ends at {end}")


def test_a_policy_fails_for_what_it_does_not_see_and_the_log_says_so_too(alpasim, tmp_path):
    clips = {"lead-01": "clean", "standing-01": "collision", "crossing-02": "collision", "bend-02": "off-road"}
    rows = alpasim("policies:ConstantVelocity", [_case(c, seed=k + 5) for k, c in enumerate(clips)], alpasim_scores=True)
    expect({c: r["outcome"] for c, r in rows.items()} == clips, f"{ {c: r['outcome'] for c, r in rows.items()} }")
    for clip, row in rows.items():
        # AlpaSim's own metrics agree about who was hit. It has no road edges.
        expect(bool(row["alpasim"]["collision_any"]) == (row["outcome"] == "collision"), f"{clip}: {row['alpasim']}")
    # What the bridge for rollouts of other runs reads from a log is what these rows say.
    code = "import json, pathlib, sys; sys.path.insert(0, sys.argv[1]); import per_clip; " \
           "print(json.dumps(per_clip.log_facts(pathlib.Path(sys.argv[2])).to_dicts()))"
    told = subprocess.run([os.environ["ALPASIM_PYTHON"], "-c", code, str(LAKEHOUSE / "evaluation" / "alpasim"), str(tmp_path)],
                          capture_output=True, text=True, timeout=60)
    facts = {f["rollout_id"]: f for f in json.loads(told.stdout.splitlines()[-1])}
    for row in rows.values():
        fact = facts[row["log"].split(os.sep)[-2]]
        expect((fact["scene_uuid"], fact["driver_seed"]) == (row["scene_uuid"], row["seed"]), f"{fact} {row['scene_uuid']}")


def test_a_drive_can_be_repeated_and_does_not_depend_on_where_the_clip_lies(alpasim, adapter, tmp_path):
    class Moved:
        name = "synthetic"

        def load(self, clip_id):
            sc = adapter.load(clip_id.split("@")[0])
            return dataclasses.replace(_moved(sc) if "@" in clip_id else sc, clip_id=clip_id)

    cases = [_case("bend-03"), _case("bend-03", seed=2), _case("crossing-04"), _case("bend-03@map", takeover_us=-4_000_000),
             _case("crossing-04@map", takeover_us=-4_000_000)]
    rows = {(r["clip_id"], r["seed"]): r for r in alpasim("policies:RouteIDM", cases, Moved())}
    first, second = (rows["bend-03", seed]["path"] for seed in (1, 2))
    expect(first == second, "two drives of a policy without chance differ")
    for clip in ("bend-03", "crossing-04"):
        here, there = rows[clip, 1], rows[f"{clip}@map", 1]
        expect(here["outcome"] == there["outcome"] == "clean" and abs(here["score"] - there["score"]) < 2e-3, f"{clip}: {here['score']} {there['score']}")
        # The scene lies on whole metres, so everything inside it is the same but for the last digits.
        apart = max(math.dist((p[1] + 512_345.4, p[2] + 5_401_234.6), q[1:3]) for p, q in zip(here["path"], there["path"]))
        expect(apart < 0.05 and there["path"][0][0] == -4_000_000, f"{clip}: {apart} m apart")


PROBES = '''
import json, pathlib
import numpy as np
from policies import Policy

class Notes(Policy):
    """Drives straight on and writes down whose boxes it is shown, and from when the last one is."""
    name = "notes"
    def plan(self, obs):
        with open(pathlib.Path(__file__).with_name("shown.jsonl"), "a") as fh:
            print(json.dumps([obs.t0_us, {track: boxes[-1].t_us for track, boxes in obs.agent_history.items()}]), file=fh)
        return [(8.0 * obs.dt_s * (k + 1), 0.0) for k in range(obs.n_steps)]

class Wild(Policy):
    """Plans what no vehicle can do: to go 200 km/h from now on, or straight to the side."""
    name = "wild"
    def plan(self, obs):
        way = [obs.dt_s * (k + 1) for k in range(obs.n_steps)]
        return [(55.0 * t, 0.0) for t in way] if obs.clip_id == "fast" else [(0.0, 8.0 * t) for t in way]

class Gives(Policy):
    """Drives straight on until something is wrong with it, which depends on the clip."""
    name = "gives"
    def __init__(self):
        self.asked = {}
    def plan(self, obs):
        n = self.asked[obs.clip_id] = self.asked.get(obs.clip_id, 0) + 1
        if obs.clip_id == "lead-01" and n == 31:
            raise ArithmeticError("out of ideas")
        if obs.clip_id == "lead-02":
            return None
        if obs.clip_id == "lead-04" and n == 11:
            return [(1.0, 0.0)]
        return [(8.0 * obs.dt_s * (k + 1), 0.0) for k in range(obs.n_steps)]

class Looks(Policy):
    """Keeps what it sees when it takes over: three images, one second apart."""
    name = "looks"
    needs_sensors = True
    def plan(self, obs):
        wanted = [obs.t0_us - 2_000_000, obs.t0_us - 1_000_000, obs.t0_us]
        frames = obs.sensors.frames("camera_front", wanted)
        if len(frames) != 3:
            raise ValueError(f"{len(frames)} images")
        target = pathlib.Path(__file__).with_name("seen.npz")
        if not target.exists():
            np.savez(target, images=np.array(frames), t0_us=obs.t0_us, times=obs.sensors.frame_times("camera_front", wanted))
        return [(8.0 * obs.dt_s * (k + 1), 0.0) for k in range(obs.n_steps)]
'''


def test_the_others_are_there_while_they_have_labels(alpasim, adapter, tmp_path):
    """In a real dataset, few tracks cover the whole clip. In synthetic.py all of them do."""
    import closed_loop
    from scenario import AgentBox

    labelled = {"whole": [(10, 200)], "late": [(80, 200)], "early": [(10, 70)], "gap": [(10, 70), (100, 200)], "once": [(90, 90)],
                "before": [(10, 20)], "after": [(180, 200)]}           # from one tenth of a second to another

    class Partial:
        name = "synthetic"

        def load(self, clip_id):
            sc = adapter.load("lead-05")                # beside the road, each 10 m further on, at 1 m/s
            return dataclasses.replace(sc, clip_id=clip_id, agents={track: [
                AgentBox(t * 100_000, track, sc.ego[0].x + 60 + 10 * n + t / 10, 12.0, 0.0, 4.5, 1.9, "car")
                for first, last in parts for t in range(first, last + 1)] for n, (track, parts) in enumerate(labelled.items())})

    (tmp_path / "probes.py").write_text(PROBES)
    row = alpasim("probes:Notes", [_case("partial")], Partial())["partial"]
    sc = Partial().load("partial")
    _, boxes = closed_loop._in_clip(sc, TAKEOVER_US, str(tmp_path / row["drive"]))
    there = {track: (b[0].t_us // 100_000, b[-1].t_us // 100_000, len(b)) for track, b in boxes.items()}
    expect(there == {"whole": (30, 170, 141), "late": (80, 170, 91), "early": (30, 70, 41), "gap": (30, 170, 141), "once": (90, 90, 1)}, f"{there}")
    # Where labels are missing in between, AlpaSim moves the car on in a straight line.
    for track, found in boxes.items():
        start = sc.agents[track][0]
        apart = max(abs(b.x - start.x - (b.t_us - start.t_us) / 1e6) for b in found)
        expect(apart < 2e-3, f"{track} is {apart} m from where it was or must have been")
    shown = {t: last for t, last in map(json.loads, (tmp_path / "shown.jsonl").read_text().splitlines())}
    expect("late" not in shown[7_900_000] and shown[8_000_000]["late"] == 8_000_000 and "after" not in shown[16_900_000], f"{shown[8_000_000]}")
    # AlpaSim shows a policy everybody whom it has shown before, as the evaluator does in open loop. The time of the box tells.
    expect(shown[16_900_000]["early"] == 7_000_000 and shown[16_900_000]["whole"] == 16_900_000, f"{shown[16_900_000]}")


def test_wild_plans_are_driven_as_well_as_a_vehicle_can(alpasim, adapter, tmp_path):
    """A network that has just begun to learn plans such things. That is a failure of the policy, and not one of the simulator."""
    (tmp_path / "probes.py").write_text(PROBES)
    clips = [_alone(adapter.load("lead-01"), name, _drives(lambda t: 12.0)) for name in ("fast", "aside")]
    rows = alpasim("probes:Wild", [_case(sc.clip_id) for sc in clips], _Clips(*clips))
    way = {name: [b - a for a, b in zip(row["path"][0][1:3], row["path"][-1][1:3])] for name, row in rows.items()}
    expect(way["fast"][0] > 300 and way["aside"][0] < 20 and abs(way["aside"][1]) > 0.5, f"{way}")


def test_a_policy_that_fails_ends_its_own_drive_only(alpasim, tmp_path):
    (tmp_path / "probes.py").write_text(PROBES)
    rows = alpasim("probes:Gives", [_case(f"lead-0{k}") for k in (1, 2, 4, 5)])
    got = {c: (r["outcome"], r["fault"], (r["end_us"] - TAKEOVER_US) // 100_000) for c, r in rows.items()}
    expect(got == {"lead-01": ("policy-fault", "plan_failed", 30), "lead-02": ("policy-fault", "no_plan", 0),
                   "lead-04": ("policy-fault", "short_plan", 10), "lead-05": ("clean", None, 120)}, f"{got}")
    expect("out of ideas" in rows["lead-01"]["detail"] and rows["lead-01"]["score"] == 0 and rows["lead-05"]["detail"] is None, f"{rows['lead-01']}")


def test_images_of_the_drive_reach_the_policy(alpasim, adapter, tmp_path):
    pytest.importorskip("cv2")
    (tmp_path / "probes.py").write_text(PROBES)
    alpasim("probes:Looks", [_case("bend-02")], cameras=("camera_front",), warmup_s=2.0)
    with np.load(tmp_path / "seen.npz") as seen:
        times, images, t0_us = seen["times"].tolist(), seen["images"], int(seen["t0_us"])
    expect(t0_us == TAKEOVER_US and times == [3_000_000, 4_000_000, 5_000_000], f"{times} at {t0_us}")
    recorded = adapter.sensor_reader("bend-02", TAKEOVER_US).frames("camera_front", times)
    differ = [(a != b).any(2).mean() for a, b in zip(images, recorded)]
    expect(max(differ) < 0.01, f"until the takeover, the images are those of the recording: {differ} of the pixels differ")
    # A policy that only has images to go by gets through a bend and stops in time.
    rows = alpasim("stand_in:ImageFollower", [_case(c) for c in ("bend-01", "bend-02", "standing-01")], cameras=("camera_front",))
    expect(all(r["outcome"] == "clean" and r["renderer_version"].startswith("stand_in") for r in rows.values()),
           f"{ {c: r['outcome'] for c, r in rows.items()} }")
    # One that only knows nuPlan's front camera gets that one on the simulated vehicle. With the camera of the clip it leaves the road.
    for own, clean in (({"cameras": ("cam_f0",), "camera_set": "nuplan"}, True), ({"cameras": ("camera_front",)}, False)):
        rows = alpasim("stand_in:NuplanFollower", [_case(c) for c in ("bend-01", "bend-02")], **own)
        expect(all((r["outcome"] == "clean") == clean for r in rows.values()), f"{own}: { {c: r['outcome'] for c, r in rows.items()} }")


def test_nothing_drives_on_when_the_evaluator_is_gone(alpasim, tmp_path):
    def left():
        return subprocess.run(["pgrep", "-a", "-s", str(run.pid)], capture_output=True, text=True).stdout.splitlines()

    run = subprocess.Popen([sys.executable, str(LAKEHOUSE / "evaluation" / "closed_loop.py"), "--policy", "route_idm",
                            "--clips", "all", "--folder", str(tmp_path), "--parallel", "4"], stdout=subprocess.DEVNULL,
                           start_new_session=True)      # every process that comes of it belongs to this session
    try:
        end = time.monotonic() + 240        # less than half a minute here, but on a busy machine it has taken more than one
        while not list(tmp_path.glob("drives/*.npz")):
            expect(run.poll() is None and time.monotonic() < end, f"no drive: {run.poll()}")
            time.sleep(0.2)
        # It, the policy, alpasim_drive.py with two processes of AlpaSim's, and four controllers.
        expect(len(left()) >= 9 and sum("spawn_main" in line for line in left()) >= 2, f"{left()}")
    finally:
        run.send_signal(signal.SIGKILL)
        run.wait()
    end = time.monotonic() + 10
    while left() and time.monotonic() < end:
        time.sleep(0.2)
    expect(not left(), f"{left()}")
