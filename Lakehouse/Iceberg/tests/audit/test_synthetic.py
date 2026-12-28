"""The synthetic dataset: is it what it says it is, and does it tell good policies from bad ones?

Everything that is tested on it later rests on this. If the recorded driver did not score 1.0 there,
or if a clip changed between two machines, a verdict on it would mean nothing."""
import collections
import math

import pytest

from .contracts import expect

SECOND = 1_000_000


@pytest.fixture
def clips(evaluation):
    """{clip_id: scenario} of the whole dataset."""
    from synthetic import SyntheticAdapter

    adapter = SyntheticAdapter()
    return {c: adapter.load(c) for c in adapter.list_clips()}


def _late_enough(sc, horizon):
    """Three moments at which there is a pose, as in a suite."""
    import evaluator

    return [max(e.t_us for e in sc.ego if e.t_us <= t) for t in evaluator.decision_times(sc, horizon_s=horizon)]


# ── the clips ────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("horizon, step", [(3.0, 0.5), (4.0, 0.5), (4.0, 0.1), (6.4, 0.1)])
def test_the_recorded_driver_scores_one(clips, horizon, step):
    """At the horizons of the policies we have: VaVAM's, the usual one, Alpamayo's."""
    import evaluator
    from policies import ReplayHuman

    below = {}
    for clip, sc in clips.items():
        for t0 in _late_enough(sc, horizon):
            row = evaluator.score_decision(ReplayHuman(), sc, t0, horizon_s=horizon, dt_s=step)
            if row["mf_pdms"] < 1.0 - 1e-9:
                below[clip, t0] = row
    expect(not below, f"{len(below)} decisions below 1.0: {below}")


FROZEN = {"ego": "8b26a1e3ecef", "agents": "907f55a5c14a", "route": "50655f008888", "road_edges": "d5e462d50e23"}


def test_the_clips_are_the_same_everywhere(clips):
    """Suites are frozen with the hash of what is in them. A clip that came out differently on
    another machine would be refused there."""
    from operator import attrgetter

    import provenance

    pose = attrgetter("t_us", "x", "y", "yaw", "vx", "vy", "z", "qx", "qy", "qz", "qw", "ax", "ay")
    box = attrgetter("t_us", "track_id", "x", "y", "yaw", "length", "width", "label")
    content = {"ego": lambda sc: [pose(e) for e in sc.ego],
               "agents": lambda sc: [[name, [box(b) for b in track]] for name, track in sc.agents.items()],
               "route": lambda sc: sc.route, "road_edges": lambda sc: sc.road_edges}
    parts = {name: provenance.text_hash([[c, of(sc)] for c, sc in clips.items()]) for name, of in content.items()}
    expect({k: v[:12] for k, v in parts.items()} == FROZEN,
           f"the clips have changed: raise synthetic.VERSION and build the suites again. {parts}")


def test_the_poses_and_the_velocities_agree(clips):
    """What a real recording got wrong once: velocities in another frame than the positions."""
    for clip, sc in clips.items():
        for a, b in zip(sc.ego, sc.ego[1:]):
            dt = (b.t_us - a.t_us) / SECOND
            moved = ((b.x - a.x) / dt, (b.y - a.y) / dt)
            mean = ((a.vx + b.vx) / 2, (a.vy + b.vy) / 2)
            expect(math.dist(moved, mean) < 0.05, f"{clip} at {a.t_us}: moves with {moved}, velocity {mean}")
            faces = a.yaw + math.remainder(b.yaw - a.yaw, 2 * math.pi) / 2
            aside = math.remainder(math.atan2(b.y - a.y, b.x - a.x) - faces, 2 * math.pi)
            expect(math.hypot(*moved) < 0.5 or abs(aside) < 0.02, f"{clip} at {a.t_us}: moves sideways")


def test_the_recorded_driver_stays_on_the_road_and_touches_nobody(clips):
    from metrics import obb_overlap

    for clip, sc in clips.items():
        for e in sc.ego[::2]:
            x, y = e.x + sc.ego_center * math.cos(e.yaw), e.y + sc.ego_center * math.sin(e.yaw)
            for track in sc.agents.values():
                b = track[round((e.t_us - track[0].t_us) / 100_000)]
                assert b.t_us == e.t_us
                hit = obb_overlap(_corners(x, y, e.yaw, sc.ego_length, sc.ego_width),
                                  _corners(b.x, b.y, b.yaw, b.length, b.width))
                expect(not hit, f"{clip}: the ego touches {b.track_id} at {e.t_us}")
            for edge in sc.road_edges:
                gap = min(math.dist((x, y), p) for p in edge)
                expect(gap > sc.ego_width / 2, f"{clip}: {gap:.2f} m to the edge of the road at {e.t_us}")


def _corners(x, y, yaw, length, width):
    c, s = math.cos(yaw), math.sin(yaw)
    return [(x + c * lx - s * wy, y + s * lx + c * wy) for lx, wy in
            ((length / 2, width / 2), (length / 2, -width / 2), (-length / 2, -width / 2), (-length / 2, width / 2))]


def test_the_five_kinds_are_what_they_say(clips):
    from synthetic import CLIPS_PER_KIND, KINDS

    kinds = collections.Counter(sc.meta["kind"] for sc in clips.values())
    expect(kinds == dict.fromkeys(KINDS, CLIPS_PER_KIND), f"{kinds}")
    speed = lambda sc: [math.hypot(e.vx, e.vy) for e in sc.ego]
    turned = lambda sc: abs(sum(math.remainder(b.yaw - a.yaw, 2 * math.pi) for a, b in zip(sc.ego, sc.ego[1:])))
    for clip, sc in clips.items():
        kind, v = sc.meta["kind"], speed(sc)
        expect(turned(sc) > math.radians(45) if kind == "bend" else turned(sc) < 1e-6, f"{clip}: {turned(sc)}")
        if kind in ("standing", "braking"):
            expect(min(v) < 0.4 * v[0], f"{clip}: slowest {min(v):.1f} m/s, at first {v[0]:.1f}")
        if kind == "standing":
            still = [t for t in sc.agents.values() if (t[0].x, t[0].y) == (t[-1].x, t[-1].y)]
            expect(len(still) == 2, f"{clip}: {len(still)} standing cars")
    expect(sum("crossing" in sc.agents for sc in clips.values()) == CLIPS_PER_KIND, "crossing traffic")
    expect({sc.meta["turn"] for sc in clips.values()} == {None, "left", "right"}, "bends go both ways")


def test_the_adapter_keeps_to_the_contract(evaluation, clips):
    pytest.importorskip("pyarrow")                              # adapters.py needs it
    import adapters

    adapter = adapters.get_adapter("synthetic")
    expect(adapter.name == "synthetic" and len(set(adapter.list_clips())) == 60, f"{adapter.list_clips()}")
    expect(adapter.load("no-such-clip") is None, "a clip that does not exist was loaded")
    drives = {adapter.clip_info(c).drive_id for c in clips}
    expect(len(drives) == 60, "clips share a drive")
    sc = clips["lead-01"]
    import pickle

    again = pickle.loads(pickle.dumps(sc))              # worker processes get it that way
    expect(again.ego == sc.ego and again.sensor_factory is sc.sensor_factory, "a clip does not survive pickling")


# ── policies on it ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def scores(clips):
    """{policy: {kind: mean MF-PDMS}} in open loop, on every second clip."""
    import evaluator
    from policies import BUILTIN

    means = {}
    for name in ("stationary", "constant_velocity", "reactive_idm", "route_idm"):
        by_kind = collections.defaultdict(list)
        for i, sc in enumerate(clips.values()):
            if i % 4 in (0, 1):                         # bends in both directions, with and without a car behind
                for t0 in _late_enough(sc, 4.0):
                    row = evaluator.score_decision(BUILTIN[name](), sc, t0, horizon_s=4.0, dt_s=0.5)
                    expect(row["status"] == "scored", f"{name} on {sc.clip_id}: {row}")
                    by_kind[sc.meta["kind"]].append(row["mf_pdms"])
        means[name] = {kind: sum(v) / len(v) for kind, v in by_kind.items()}
        means[name]["all"] = sum(sum(v) for v in by_kind.values()) / sum(len(v) for v in by_kind.values())
    return means


def test_policies_come_out_in_the_order_they_should(scores):
    order = sorted(scores, key=lambda name: scores[name]["all"])
    expect(order[0] == "stationary" and order[-1] == "route_idm", f"{scores}")
    expect(scores["route_idm"]["all"] > scores["constant_velocity"]["all"] + 0.1, f"{scores}")
    for kind in ("braking", "standing"):
        expect(scores["constant_velocity"][kind] < 0.6 < scores["route_idm"][kind], f"{kind}: {scores}")
    # Open loop has no road: whoever goes straight on in a bend is not found out before he is
    # driven in closed loop with the edges of the road.
    expect(scores["constant_velocity"]["bend"] > 0.95, f"{scores}")


def test_images_alone_are_enough_to_follow_the_lane_and_to_stop(clips):
    pytest.importorskip("cv2")
    import evaluator
    from policies import Way
    from stand_in import ImageFollower

    worst = {}
    for clip in ("bend-01", "bend-02", "bend-03", "bend-04", "standing-01", "braking-01", "lead-02"):
        sc, policy = clips[clip], ImageFollower()
        for t0 in _late_enough(sc, 4.0):
            row = evaluator.score_decision(policy, sc, t0, horizon_s=4.0, dt_s=0.5)
            expect(row["status"] == "scored", f"{clip}: {row}")
            expect(row["nc"] == 1.0, f"{clip} at {t0}: ran into something: {row}")
            # The plan keeps to the lane: seen from the road, not from the recorded driver.
            way, e = Way(sc.route), sc.ego_at(t0)
            for x, y in row["plan"]:
                world = (e.x + math.cos(e.yaw) * x - math.sin(e.yaw) * y,
                         e.y + math.sin(e.yaw) * x + math.cos(e.yaw) * y)
                worst[clip] = max(worst.get(clip, 0.0), abs(way.locate(*world)[1]))
    expect(max(worst.values()) < 0.8, f"metres beside the middle of the lane: {worst}")


# ── images ───────────────────────────────────────────────────────────────────────────────

def test_an_image_shows_what_is_there_then(clips):
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    import stand_in

    sc = clips["lead-02"]
    camera, t0 = sc.cameras["camera_front"], sc.ego[80].t_us
    reader = sc.sensor_factory(sc.clip_id, t0)
    image = reader.frames(camera.name, [t0])[0]
    expect(image.shape == (camera.height, camera.width, 3) and image.dtype == np.uint8, f"{image.shape}")
    # The back of the car ahead stands where a pinhole camera has to show it, and it is red: a
    # policy that takes the image for BGR would see a blue one.
    e, lead = sc.ego[80], sc.agents["lead"][80]
    away = math.dist((e.x, e.y), (lead.x, lead.y)) - lead.length / 2 - camera.position[0]
    red = np.argwhere((image == stand_in.ACTOR).all(2))
    bottom, left, right = red[:, 0].max(), red[:, 1].min(), red[:, 1].max()
    expect(abs(bottom - (camera.cy + camera.fy * camera.position[2] / away)) < 2, f"bottom at row {bottom}")
    expect(abs((right - left) - camera.fx * lead.width / away) < 3, f"{right - left} pixels wide")
    expect(abs((left + right) / 2 - camera.cx) < 2, f"in the middle of the lane, at column {(left + right) / 2}")
    # 0.09 s later there is no newer image; and there is none from after the decision.
    expect(reader.frame_times(camera.name, [t0 - 10_000]) == [sc.ego[79].t_us], "not the last image before")
    with pytest.raises(ValueError, match="past decision time"):
        reader.frames(camera.name, [t0 + 1])
    expect(list(reader.frames(camera.name, [0])) == [], "an image from before the clip")
    with pytest.raises(KeyError, match="there is no camera_rear"):
        reader.frames("camera_rear", [t0])


@pytest.mark.parametrize("name", ["camera_rear_left_70fov", "cam_l0", "a fisheye that looks up a little"])
def test_a_drawing_is_right_through_any_lens_and_in_any_direction(clips, name):
    """Edge line and road users are where cameras.pixels() says, which is tested against OpenCV."""
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    import cameras
    import registry
    import stand_in
    from frames import Frame, heading, rotation, turned
    from scenario import AgentBox, Camera

    sc = clips["bend-03"]
    e = sc.ego[90]
    sets = {**registry.camera_set("nvidia"), **registry.camera_set("nuplan")}
    camera = sets.get(name) or Camera(name, 1280, 960, 400.0, 400.0, 640.0, 480.0, (0.0, 0.9, 1.0), turned(heading(1.2), (-0.545, 0.545, -0.45, 0.45)),
                                      "fisheye", (0.02, -0.01, 0.003, -0.0005))
    left = camera.position[1] > 0
    vehicle = Frame((e.x, e.y, 0.4), turned(heading(e.yaw), (math.sin(0.01), 0.0, 0.0, math.cos(0.01))))
    away = np.radians(cameras.looks_deg(camera)) + e.yaw
    x, y = e.x + 12 * math.cos(away), e.y + 12 * math.sin(away)
    car = AgentBox(e.t_us, "car", x, y, 0.4, 4.4, 1.8, "automobile")

    def at(points):
        ways = (vehicle.into(points) - camera.position) @ rotation(*camera.rotation)
        return cameras.pixels(camera, ways)

    image = stand_in.draw(camera, vehicle.position, vehicle.attitude, sc.road_edges, [car])
    line = np.array(sc.road_edges[0 if left else 1])
    line = line[np.linalg.norm(line - (e.x, e.y), axis=1) < 25.0]
    seen = at(np.column_stack([line, np.zeros(len(line))]))
    seen = np.round(seen[((seen > 1) & (seen < (camera.width - 2, camera.height - 2))).all(1)]).astype(int)
    colours = image[seen[:, 1], seen[:, 0]]
    clear = (colours != stand_in.ACTOR).any(1)
    expect(clear.sum() > 5 and (colours[clear] == stand_in.EDGE).all(1).mean() > 0.9, f"{len(seen)} points of the line, seen as {colours}")
    box = Frame((x, y, 0.0), heading(car.yaw))
    corners = at(box.out([(i * 2.2, j * 0.9, z) for i in (-1, 1) for j in (-1, 1) for z in (0.0, 1.5)]))
    rows, columns = np.nonzero((image == stand_in.ACTOR).all(2))
    found, want = (columns.min(), rows.min(), columns.max(), rows.max()), (*corners.min(0), *corners.max(0))
    # Straight edges are bent by the lens, so the corners need not be the outermost points.
    expect(np.abs(np.subtract(found, want)).max() < (2.0 if camera.model == "pinhole" else 12.0), f"{found} and {want}")


def test_a_road_user_that_drives_through_the_vehicle_is_left_out(clips):
    """The recorded one behind does not know that the simulated vehicle is slower. Its roof would fill half of the image."""
    pytest.importorskip("cv2")
    import stand_in
    from scenario import AgentBox

    camera = clips["lead-01"].cameras["camera_front"]

    def red(x, height=0.0):
        image = stand_in.draw(camera, (0.0, 0.0, height), (0.0, 0.0, 0.0, 1.0), None, [AgentBox(0, "behind", x, 0.1, 0.0, 4.5, 1.8, "automobile")])
        return (image == stand_in.ACTOR).all(2).mean()

    ahead = camera.position[0]
    expect(red(ahead) == red(ahead + 2.2) == 0.0, "the camera is in it")
    expect(red(ahead, 0.3) == red(ahead + 2.2, 0.3) == 0.0, "the camera is right above its roof")
    expect(red(ahead + 2.4) > 0.3 and red(ahead + 2.4, 0.3) > 0.3, "it stands right before the camera")
    expect(red(ahead - 2.4) == 0.0, "it is behind the camera")


def test_a_policy_that_does_not_see_its_line_stops(clips):
    """Somebody right ahead hides the line. And without a line and without anybody, nothing can be said."""
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    import dataclasses

    import evaluator
    import stand_in

    sc = clips["lead-01"]
    e, seen = sc.ego[80], sc.agents["lead"][80]
    width = np.repeat(np.array(stand_in.ACTOR, np.uint8)[None], sc.cameras["camera_front"].width, 0)

    class Reader:
        def __init__(self, clip_id, now_us):
            self.now_us = now_us

        def frames(self, camera, t_us):
            image = np.full((360, 640, 3), stand_in.GROUND, np.uint8)
            if self.now_us == e.t_us:
                image[150:260] = width              # a wall from side to side, 6 m ahead
            return [image] * len(t_us)

    blocked = dataclasses.replace(sc, sensor_factory=Reader)
    row = evaluator.score_decision(stand_in.ImageFollower(), blocked, e.t_us, horizon_s=4.0, dt_s=0.5)
    expect(row["status"] == "scored" and max(abs(y) for _, y in row["plan"]) < 1e-6, f"{row}")
    far = [b[0] - a[0] for a, b in zip([(0.0, 0.0), *row["plan"]], row["plan"])]
    expect(far[-1] < 0.5 < far[0] and seen is not None, f"it does not stop: {row['plan']}")
    row = evaluator.score_decision(stand_in.ImageFollower(), blocked, sc.ego[60].t_us, horizon_s=4.0, dt_s=0.5)
    expect(row["reason"] == "plan_failed" and "no edge line in the image" in row["detail"], f"{row}")


# ── what a policy is told about the way ──────────────────────────────────────────────────

def test_a_policy_sees_the_route_ahead(clips):
    """In the shape in which AlpaSim gives it, so that a policy gets the same in both."""
    import dataclasses

    import evaluator
    from scenario import ROUTE_LENGTH_M, ROUTE_POINTS, route_ahead

    straight = [(float(x), 2.0) for x in range(0, 1001, 10)]
    ahead = route_ahead(straight, 103.0, -1.0)
    expect(len(ahead) == ROUTE_POINTS == 20 and ahead[0] == pytest.approx((103.0, 2.0)), f"{ahead}")
    expect(ahead[-1] == pytest.approx((103.0 + ROUTE_LENGTH_M, 2.0)), f"{ahead[-1]}")
    steps = [math.dist(a, b) for a, b in zip(ahead, ahead[1:])]
    expect(min(steps) == pytest.approx(max(steps)), f"{steps}")
    expect(len(route_ahead(straight, 960.0, 2.0)) == 1 + int(40 / (80 / 19)), "goes on beyond the end of the route")

    for clip, turn in (("bend-01", "left"), ("bend-02", "right"), ("lead-01", "straight")):
        sc, told = clips[clip], []
        for e in sc.ego[20:180:10]:
            obs = evaluator._observation(sc, e.t_us)
            expect(math.dist(obs.route[0], (e.x, e.y)) < 0.1, f"{clip}: the route starts {obs.route[0]}, the ego is at {e}")
            told.append(obs.command)
        expect(set(told) == {turn, "straight"} if turn != "straight" else set(told) == {"straight"}, f"{clip}: {told}")
        expect(told[0] == "straight", f"{clip}: turns before the bend: {told}")
    without = dataclasses.replace(clips["lead-01"], route=None)
    expect(evaluator._observation(without, without.ego[50].t_us).command is None, "a command without a route")
