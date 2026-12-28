"""A policy behind its server is the same policy: it gets the same things to see, its plans get the
same scores, and its failures the same reasons, whoever asks."""
import ast
import contextlib
import dataclasses
import json
import math
import os
import sys
import types

import pytest

from .contracts import LAKEHOUSE, expect

pytest.importorskip("grpc")
np = pytest.importorskip("numpy")

PROTO_FILES = {"common.proto": "afcc22b0d251aab3", "egodriver.proto": "1c26f4c051027f5c",
               "sensorsim.proto": "8b5198b4a238692a", "traffic.proto": "8a4da61be7df5ed0"}
SERVER_SIDE = ("frames", "metrics", "policies", "policy_server", "protocol", "provenance", "scenario")


@pytest.fixture
def ask(evaluation):
    """ask(policy, images=()) -> the same policy behind a server in this process."""
    import policy_client
    import policy_server

    running = []

    def start(policy, images=(), **about):
        server, address = policy_server.serve(policy_server.PolicyServer(policy, 4.0, 0.1, about))
        running.append(server)
        return policy_client.RemotePolicy(policy.name, address, images)

    yield start
    for server in running:
        server.stop(0)


def _probe(plan, **attributes):
    return types.SimpleNamespace(**{"name": "probe", "plan": plan, **attributes})


def _same(here, there, plan_m=1e-3, score=1e-4):
    """What differs between two rows of score_decision, as text."""
    if here["status"] != "scored" or there["status"] != "scored":
        return "" if (here["status"], here["reason"]) == (there["status"], there["reason"]) else f"{here} {there}"
    apart = max(math.dist(p, q) for p, q in zip(here["plan"], there["plan"]))
    wrong = [f"plan {apart:.2g} m apart"] if apart > plan_m or len(here["plan"]) != len(there["plan"]) else []
    wrong += [k for k in ("nc", "ttc", "collision_track") if here[k] != there[k]]
    wrong += [k for k in ("ep", "hc", "ec", "mf_pdms") if abs(here[k] - there[k]) > score]
    return f"{here['clip_id']} at {here['t0_us']}: {', '.join(wrong)}" if wrong else ""


@pytest.mark.parametrize("name", ["stationary", "constant_velocity", "constant_turn_rate", "reactive_idm", "route_idm"])
def test_a_reference_policy_scores_the_same_through_the_server(ask, name):
    import evaluator
    import policies
    from synthetic import SyntheticAdapter

    adapter, policy = SyntheticAdapter(), policies.load(name)
    remote, wrong = ask(policy), []
    for clip in adapter.list_clips()[::3]:
        sc = adapter.load(clip)
        for t0 in evaluator.decision_times(sc, horizon_s=6.4):
            for horizon_s, dt_s in ((4.0, 0.5), (6.4, 0.1)):
                rows = [evaluator.score_decision(p, sc, t0, horizon_s=horizon_s, dt_s=dt_s) for p in (policy, remote)]
                wrong.append(_same(*rows))
    expect(len(wrong) == 120 and not any(wrong), "\n".join(filter(None, wrong)))


def _hilly(sc):
    """The clip on a slope, in map coordinates far from the origin, with a clock that starts before 0."""
    pitch, roll = math.radians(-4.0), math.radians(2.0)

    def up(e):
        from frames import turned

        tilt = turned((0, math.sin(pitch / 2), 0, math.cos(pitch / 2)), (math.sin(roll / 2), 0, 0, math.cos(roll / 2)))
        q = turned((0, 0, math.sin(e.yaw / 2), math.cos(e.yaw / 2)), tilt)
        w = math.atan2(2 * (q[3] * q[2] + q[0] * q[1]), 1 - 2 * (q[1] ** 2 + q[2] ** 2))
        return dict(zip(("qx", "qy", "qz", "qw"), q), yaw=w, z=30.0 + 0.05 * e.x)

    def move(item, **more):
        return dataclasses.replace(item, t_us=item.t_us - 9_000_000, x=item.x + 512_345.0, y=item.y + 5_401_234.0, **more)

    return dataclasses.replace(
        sc, ego=[move(e, **up(e)) for e in sc.ego], agents={k: [move(b) for b in t] for k, t in sc.agents.items()},
        route=[(x + 512_345.0, y + 5_401_234.0) for x, y in sc.route])


@pytest.mark.parametrize("clip", ["bend-01", "crossing-04", "standing-07"])
def test_hills_map_coordinates_and_an_early_clock_change_nothing(ask, clip):
    import evaluator
    import policies
    from synthetic import SyntheticAdapter

    sc, policy, wrong = _hilly(SyntheticAdapter().load(clip)), policies.RouteIDM(), []
    for t0 in (-6_000_000, 0, 3_000_000):
        rows = [evaluator.score_decision(p, sc, t0, horizon_s=4.0, dt_s=0.5) for p in (policy, ask(policy))]
        expect(rows[0]["status"] == "scored", f"{rows[0]}")
        wrong.append(_same(*rows))
    expect(not any(wrong), "\n".join(filter(None, wrong)))


def test_the_end_of_a_route_reaches_the_policy_through_the_server(ask, evaluation):
    from scenario import EgoState, Observation

    seen = []
    remote = ask(_probe(lambda obs: seen.append(obs.route) or [(1.0, 0.0)] * obs.n_steps))
    past = [EgoState(k * 100_000, 0.8 * (k - 20), 0.0, 0.0, 8.0, 0.0) for k in range(1, 21)]
    for route in ([], None, [(4.0, 0.0), (8.0, 0.5)]):
        remote.plan(Observation("a", "", 2_000_000, past, {}, 4.8, 2.0, 4.0, 0.5, route=route))
        expect(seen[-1] == route or route and np.allclose(seen[-1], route, atol=1e-4), f"{route}: {seen[-1]}")


def test_a_policy_sees_the_same_through_the_server(ask):
    """Everything in an observation, in the frame of the vehicle: that is what must not differ."""
    import evaluator
    from synthetic import SyntheticAdapter

    seen = []

    def plan(obs):
        e = obs.ego_state
        c, s = math.cos(e.yaw), math.sin(e.yaw)

        def place(x, y):
            return [c * (x - e.x) + s * (y - e.y), c * (y - e.y) - s * (x - e.x)]

        def turn(yaw):
            return math.remainder(yaw - e.yaw, 2 * math.pi)

        seen.append({
            "exact": [obs.clip_id, obs.t0_us, obs.horizon_s, obs.dt_s, obs.seed, obs.n_steps, obs.command,
                      [q.t_us for q in obs.ego_history], list(obs.agent_history),
                      [(b.t_us, b.track_id, b.label) for t in obs.agent_history.values() for b in t]],
            "close": [*[v for q in obs.ego_history for v in (
                          *place(q.x, q.y), turn(q.yaw), c * q.vx + s * q.vy, c * q.vy - s * q.vx, q.ax, q.ay, q.z - e.z)],
                      *[v for t in obs.agent_history.values() for b in t for v in (
                          *place(b.x, b.y), turn(b.yaw), b.length, b.width)],
                      *[v for p in obs.route for v in place(*p)], obs.ego_length, obs.ego_width, obs.ego_center],
            "cameras": obs.cameras})
        return [(0.0, 0.0)] * obs.n_steps

    sc, policy = SyntheticAdapter().load("bend-03"), _probe(plan)
    for asked in (policy, ask(policy)):
        row = evaluator.score_decision(asked, sc, 12_000_000, horizon_s=3.0, dt_s=0.25, seed=2**32 - 1)
        expect(row["status"] == "scored", f"{row}")
    here, there = seen
    expect(here["exact"] == there["exact"], f"{here['exact']} {there['exact']}")
    expect(here["exact"][4] not in (None, 0, 2**32 - 1), f"the seed is the one of the clip: {here['exact'][4]}")
    apart = np.abs(np.array(here["close"]) - there["close"])
    expect(len(apart) > 500 and apart.max() < 1e-4, f"{apart.max()} at {apart.argmax()} of {len(apart)}")
    a, b = (next(iter(s["cameras"].values())) for s in (here, there))
    expect(dataclasses.replace(a, position=(), rotation=()) == dataclasses.replace(b, position=(), rotation=())
           and np.allclose(a.position + a.rotation, b.position + b.rotation, atol=1e-6), f"{a} {b}")


def test_images_reach_the_policy_unchanged_and_with_their_time(ask):
    pytest.importorskip("cv2")
    import evaluator
    import stand_in
    from synthetic import SyntheticAdapter

    sc, seen = SyntheticAdapter().load("standing-02"), []

    def plan(obs):
        wanted = [obs.t0_us - 1_050_000, obs.t0_us - 20_000, obs.t0_us]
        seen.append((obs.sensors.frame_times("camera_front", wanted), obs.sensors.frames("camera_front", wanted)))
        with pytest.raises(ValueError):
            obs.sensors.frames("camera_front", [obs.t0_us + 1])
        with pytest.raises(LookupError):
            obs.sensors.frames("camera_rear", [obs.t0_us])
        return [(0.0, 0.0)] * obs.n_steps

    policy = _probe(plan, needs_sensors=True)
    for asked in (policy, ask(policy, [("camera_front", 12, 0.1)])):
        row = evaluator.score_decision(asked, sc, 9_030_000, horizon_s=4.0, dt_s=0.5)
        expect(row["status"] == "scored", f"{row}")
    (times, images), (sent_times, sent_images) = seen
    expect(times == sent_times == [7_900_000, 9_000_000, 9_000_000], f"{times} {sent_times}")
    expect(all(np.array_equal(a, b) for a, b in zip(images, sent_images)), "an image has changed on the way")
    follower = stand_in.ImageFollower()
    rows = [evaluator.score_decision(p, sc, t0, horizon_s=4.0, dt_s=0.5) for t0 in (6_000_000, 9_000_000)
            for p in (follower, ask(follower, [("camera_front", 1, 0.1)]))]
    expect(not _same(*rows[:2]) and not _same(*rows[2:]) and rows[0]["status"] == "scored", f"{rows}")


def test_images_that_do_not_exist_are_nobodys_failure(ask):
    import evaluator
    from synthetic import SyntheticAdapter

    sc, policy = SyntheticAdapter().load("lead-01"), _probe(lambda obs: 1 / 0, needs_sensors=True)
    cases = {"from before the recording": (sc, "camera_front"), "of another camera": (sc, "camera_rear"),
             "without any": (dataclasses.replace(sc, sensor_factory=None), "camera_front")}
    for what, (scene, camera) in cases.items():
        row = evaluator.score_decision(ask(policy, [(camera, 8, 0.5)]), scene, 4_000_000, horizon_s=4.0, dt_s=0.5)
        expect(row["reason"] == "no_images" and "camera" in row["detail"], f"{what}: {row}")
    expect("no_images" not in evaluator.POLICY_FAULTS, "missing images count against the policy")


@pytest.mark.parametrize("reason, plan", [
    ("plan_failed", lambda obs: 1 / 0),
    ("no_plan", lambda obs: None),
    ("short_plan", lambda obs: [(1.0, 0.0)] * (obs.n_steps - 1)),
    ("bad_plan", lambda obs: [(1.0,)] * obs.n_steps),
    ("bad_plan", lambda obs: [(1.0, 0.0), (float("nan"), 0.0)] * obs.n_steps)])
def test_a_failure_has_the_same_reason_through_the_server(ask, reason, plan):
    import evaluator
    from synthetic import SyntheticAdapter

    sc, policy = SyntheticAdapter().load("lead-01"), _probe(plan)
    rows = [evaluator.score_decision(p, sc, 8_000_000, horizon_s=4.0, dt_s=0.5) for p in (policy, ask(policy))]
    expect([r["reason"] for r in rows] == [reason, reason], f"{rows}")
    said = [str(r["detail"]).split(": [")[0] for r in rows]         # without the numbers, which may have been turned
    expect(said[0] == said[1] and rows[1]["plan_s"] > 0, f"{rows}")


def test_what_goes_wrong_before_the_policy_is_asked_does_not_count_against_it(ask, monkeypatch):
    import evaluator
    import policies
    import policy_client
    from synthetic import SyntheticAdapter

    def row(images=()):
        return evaluator.score_decision(ask(policies.Stationary(), images), sc, 8_000_000, horizon_s=4.0, dt_s=0.5)

    sc = SyntheticAdapter().load("lead-01")
    monkeypatch.setitem(sys.modules, "cv2", None)               # as if it were not installed
    expect(row()["status"] == "scored", "a policy that gets no images needs OpenCV")
    blind = row([("camera_front", 1, 0.1)])
    monkeypatch.setattr(policy_client, "_told", lambda obs, later, local: 1 / 0)
    broken = row()
    expect(blind["reason"] == "clip_failed" and "cv2" in blind["detail"], f"{blind}")
    expect(broken["reason"] == "clip_failed" and broken["detail"] == "ZeroDivisionError: division by zero", f"{broken}")
    expect("clip_failed" not in evaluator.POLICY_FAULTS, "it counts against the policy")


@pytest.mark.parametrize("said, understood", [(b"", {}), (b"ready", {}), (b"[1, 2]", {}), (b"7", {}), (b'{"plan_s": 0.5}', {"plan_s": 0.5})])
def test_a_server_that_is_not_ours_may_say_anything_beside_the_plan(evaluation, said, understood):
    import policy_client
    import protocol as wire

    answer = wire.driver.DriveResponse()
    answer.debug_info.unstructured_debug_info = said
    expect(policy_client._said(answer) == understood, f"{said} is taken for {policy_client._said(answer)}")


def test_a_lost_server_stops_the_run_and_its_own_error_does_not_count_against_the_policy(ask, monkeypatch):
    import evaluator
    import policies
    import policy_client
    import policy_server
    from synthetic import SyntheticAdapter

    adapter = SyntheticAdapter()
    with pytest.raises(policies.NoPlan, match="127.0.0.1:1"):
        evaluator.evaluate(policy_client.RemotePolicy("gone", "127.0.0.1:1"), adapter, ["lead-01"])
    remote = ask(policies.Stationary())
    monkeypatch.setattr(policy_server.Session, "observation", lambda session, now_us: 1 / 0)
    row = evaluator.score_decision(remote, adapter.load("lead-01"), 8_000_000, horizon_s=4.0, dt_s=0.5)
    expect(row["reason"] == "clip_failed" and "division by zero" in row["detail"], f"{row}")


# ── as AlpaSim asks it ───────────────────────────────────────────────────────────────────

class _Context:
    def __init__(self, metadata=()):
        self.metadata = metadata

    def invocation_metadata(self):
        return self.metadata


def _drive(server, wire, poses, *, tracks=(), route=None, seed=7, now=None):
    """What AlpaSim sends for one step, and the answer. `poses`: (t_us, x, y, yaw) in the local
    frame; `tracks`: {id: [(t_us, x, y, yaw)]} and `route`: [(x, y)], both seen from the vehicle."""
    from frames import heading

    opening = wire.driver.DriveSessionRequest(session_uuid="s", random_seed=seed)
    opening.rollout_spec.vehicle.bounding_box.size_x, opening.rollout_spec.vehicle.bounding_box.size_y = 4.8, 2.0
    opening.rollout_spec.vehicle.rig_to_bounding_box.CopyFrom(wire.pose((1.4, 0, 0.8), heading(0)))
    server.start_session(opening, _Context())
    now = poses[-1][0] if now is None else now
    if tracks:
        seen = wire.driver.VectorizedObservation(session_uuid="s", timestamp_us=now)
        for track, boxes in tracks.items():
            actor = seen.obstacles.add(object_id=track, label_class="automobile",
                                       aabb=wire.common.AABB(size_x=4.6, size_y=1.9, size_z=1.5))
            for t, x, y, yaw in boxes:
                actor.trajectory.poses.add(timestamp_us=t, pose=wire.pose((x, y, 0.7), heading(yaw)))
        server.submit_vectorized_observation(seen, _Context())      # before the pose, which AlpaSim allows
    if route is not None:
        server.submit_route(wire.driver.RouteRequest(session_uuid="s", route=wire.driver.Route(
            timestamp_us=now, waypoints=[wire.common.Vec3(x=x, y=y) for x, y in route])), _Context())
    motion = wire.driver.RolloutEgoTrajectory(session_uuid="s")
    for t, x, y, yaw in poses:
        motion.trajectory.poses.add(timestamp_us=t, pose=wire.pose((x, y, 0.0), heading(yaw)))
        motion.dynamic_states.add()                                 # no speed: AlpaSim drives the recorded path
    server.submit_egomotion_observation(motion, _Context())
    return server.drive(wire.driver.DriveRequest(session_uuid="s", time_now_us=now, time_query_us=now + 100_000), _Context())


def _curve(n=16, speed=8.0, turn=0.2, start=5_000_000):
    """n poses at 10 Hz on a circle, with a steady speed, starting at (3, -2) towards 2.0 rad."""
    out, x, y, yaw = [], 3.0, -2.0, 2.0
    for i in range(n):
        out.append((start + i * 100_000, x, y, yaw))
        x, y, yaw = (x + 0.1 * speed * math.cos(yaw + 0.05 * turn), y + 0.1 * speed * math.sin(yaw + 0.05 * turn),
                     yaw + 0.1 * turn)
    return out


@pytest.mark.parametrize("n", [2, 3, 16])
def test_a_speed_that_is_missing_is_read_from_the_positions(evaluation, n):
    """AlpaSim 0.134.0 reports none as long as it drives the recorded path itself."""
    import policy_server
    import protocol

    seen = []
    policy = _probe(lambda obs: seen.append(obs) or [(0.0, 0.0)] * obs.n_steps)
    _drive(policy_server.PolicyServer(policy, 4.0, 0.1), protocol, _curve(n))
    for e in seen[0].ego_history:
        speed, course = math.hypot(e.vx, e.vy), math.atan2(e.vy, e.vx)
        expect(abs(speed - 8.0) < 0.02 and abs(math.remainder(course - e.yaw, 2 * math.pi)) < (0.02 if n > 2 else 0.05),
               f"{speed} m/s, {course - e.yaw} rad off, at {e.t_us}")
    still = [(t, 3.0, -2.0, 2.0) for t, *_ in _curve()]
    _drive(policy_server.PolicyServer(policy, 4.0, 0.1), protocol, still)
    expect(all(math.hypot(e.vx, e.vy) < 1e-4 for e in seen[1].ego_history), "a vehicle that stands moves")


def test_tracks_and_route_are_read_in_the_frame_of_the_vehicle(evaluation):
    """In the trial for the plan a policy took them for local, and ran into the car ahead."""
    import policy_server
    import protocol

    seen = []
    policy = _probe(lambda obs: seen.append(obs) or [(1.0, 0.0)] * obs.n_steps)
    poses = _curve()
    now, x, y, yaw = poses[-1]
    nan = float("nan")
    _drive(policy_server.PolicyServer(policy, 4.0, 0.1), protocol, poses, route=[(0.0, -0.5), (10.0, -0.5), (nan, nan)],
           tracks={"lead": [(now - 100_000, 19.0, 1.0, 0.1), (now, 20.0, 1.0, 0.1)]})
    obs = seen[0]
    ahead = [(x + 20 * math.cos(yaw) - math.sin(yaw), y + 20 * math.sin(yaw) + math.cos(yaw))]
    box = obs.agent_history["lead"][-1]
    expect(math.dist((box.x, box.y), ahead[0]) < 1e-4 and abs(math.remainder(box.yaw - yaw - 0.1, 2 * math.pi)) < 1e-5
           and (box.length, box.width, box.label) == (pytest.approx(4.6), pytest.approx(1.9), "automobile"), f"{box}")
    way = [(x + 0.5 * math.sin(yaw), y - 0.5 * math.cos(yaw)),
           (x + 10 * math.cos(yaw) + 0.5 * math.sin(yaw), y + 10 * math.sin(yaw) - 0.5 * math.cos(yaw))]
    expect(np.allclose(obs.route, way, atol=1e-4), f"{obs.route} {way}")
    expect((obs.ego_length, obs.ego_width, obs.ego_center) == pytest.approx((4.8, 2.0, 1.4)), f"{obs}")
    # Where the route has ended, AlpaSim sends points that are none. That is something else than no route.
    for sent, seen_as, command in (([(nan, nan)] * 20, [], "straight"), ([], [], "straight"), (None, None, None)):
        _drive(policy_server.PolicyServer(policy, 4.0, 0.1), protocol, poses, route=sent)
        expect((seen[-1].route, seen[-1].command) == (seen_as, command), f"{sent}: {seen[-1].route}, {seen[-1].command}")


def _on_route(speed, route, horizon_s=10.0, **more):
    """What route_idm plans from (0, 0) along x: its places, and its speed on the way to each."""
    from policies import RouteIDM
    from scenario import EgoState, Observation

    past = [EgoState(k * 100_000, speed * (k - 20) / 10, 0.0, 0.0, speed, 0.0) for k in range(21)]
    plan = RouteIDM().plan(Observation("a", "", 2_000_000, past, {}, 4.8, 2.0, horizon_s, 0.1, ego_center=1.4, route=route, **more))
    return plan, [math.dist(a, b) * 10 for a, b in zip([(0.0, 0.0), *plan], plan)]


def test_a_route_that_ends_is_followed_to_its_end(evaluation):
    """A route has 20 points over 80 m. With fewer, it ends less than 4 m after the last of them."""
    whole = [(4.0 * k, 0.0) for k in range(20)]
    for speed in (3.0, 8.0, 11.0):
        free = _on_route(speed, whole)[1]
        expect(min(free) >= speed - 0.01, f"with 80 m ahead, nobody brakes for the end of it: {min(free)} m/s")
        for n in (12, 6, 3):
            plan, speeds = _on_route(speed, whole[:n])
            brakes = max((a - b) * 10 for a, b in zip(speeds, speeds[1:]))
            enough = speed ** 2 / (2 * 2.5) < 4.0 * (n - 1) + 2.0
            expect(speeds[-1] < 0.6 and brakes < 2.6, f"{n} points at {speed} m/s: {speeds[-1]} m/s at the end, brakes with {brakes}")
            expect(not enough or 4.0 * (n - 1) - 0.1 < plan[-1][0] < 4.0 * n, f"{n} points at {speed} m/s: it stands at {plan[-1][0]}")
        for gone in ([], whole[:1]):            # at its end: it stops, and no harder than it is comfortable
            plan, speeds = _on_route(speed, gone)
            brakes = max((a - b) * 10 for a, b in zip([speed, *speeds], speeds))
            expect(speeds[-1] < 0.6 and brakes < 2.6 and plan[-1][0] < speed ** 2 / (2 * 2.5) + 2.5 and abs(plan[-1][1]) < 1e-6,
                   f"{len(gone)} points at {speed} m/s: {plan[-1]}, brakes with {brakes}")
    with pytest.raises(ValueError, match="needs a route"):
        _on_route(8.0, None)
    # Whoever stands in the way before that is still what it brakes for.
    from scenario import AgentBox

    from policies import RouteIDM
    from scenario import EgoState, Observation

    past = [EgoState(k * 100_000, 0.8 * (k - 20), 0.0, 0.0, 8.0, 0.0) for k in range(21)]
    stands = {"car": [AgentBox(k * 100_000, "car", 25.0, 0.0, 0.0, 4.6, 1.9, "car") for k in range(21)]}
    plan = RouteIDM().plan(Observation("a", "", 2_000_000, past, stands, 4.8, 2.0, 10.0, 0.1, ego_center=1.4, route=whole[:9]))
    expect(plan[-1][0] + 1.4 + 2.4 < 25.0 - 2.3, f"it runs into the car, at {plan[-1][0]}")


@pytest.mark.parametrize("bend", [0.0, 1 / 20, -1 / 20, 1 / 60], ids=["straight on", "left", "right", "a wide bend"])
def test_who_comes_from_behind_is_not_braked_for_and_who_cuts_in_is(evaluation, bend):
    """In a recording the others close up on a vehicle that is slower than the recorded one, and drive on through it."""
    from policies import RouteIDM
    from scenario import AgentBox, EgoState, Observation

    def place(way, aside=0.0):
        turn = way * bend
        x, y = (math.sin(turn) / bend, (1 - math.cos(turn)) / bend) if bend else (way, 0.0)
        return x - aside * math.sin(turn), y + aside * math.cos(turn), turn

    def driven(way=None, speed=0.0, aside=0.0, over=0.0, length=4.6, width=1.9, own=5.0):
        """How far it plans to go within four seconds, with another one whose middle is so far ahead, or behind."""
        now, times = 2_000_000, range(-20, 1)
        past = [EgoState(now + k * 100_000, x, y, yaw, own * math.cos(yaw), own * math.sin(yaw))
                for k in times for x, y, yaw in [place(own * k / 10)]]
        other = {} if way is None else {"other": [AgentBox(now + k * 100_000, "other", *place(way + speed * k / 10, aside + over * k / 10),
                                                           length, width, "car") for k in times]}
        plan = RouteIDM().plan(Observation("a", "", now, past, other, 4.8, 2.0, 4.0, 0.1, ego_center=1.4,
                                           route=[place(4.0 * k)[:2] for k in range(20)]))
        return sum(math.dist(a, b) for a, b in zip([(0.0, 0.0), *plan], plan))

    alone = driven()
    expect(alone > 20.0, f"on a free road it drives {alone} m")
    for what, other in {
            "a car, 8 m behind": (-8.0, 10.0), "a car, 14 m behind": (-14.0, 10.0), "a car at its bumper": (-4.0, 6.0),
            "a bus": (-10.5, 9.0, 0.0, 0.0, 12.0, 2.5), "a bicycle beside its door": (0.0, 7.0, 1.5, 0.0, 1.8, 0.6),
            "a car in the next lane": (-9.0, 10.0, 3.5), "a car in the lane on the other side": (-9.0, 10.0, -3.5)}.items():
        expect(abs(driven(*other) - alone) < 0.01, f"it brakes for {what}: {driven(*other)} and not {alone} m")
    expect(abs(driven(-10.5, 6.0, length=12.0, width=2.5, own=0.0) - driven(own=0.0)) < 0.01, "it does not drive off, because of a bus behind it")
    for what, other in {
            "a car that stands": (15.0,), "a car that is slower": (15.0, 2.0), "a car that cuts in": (-5.0, 13.0, 3.5, -1.5),
            "a bus that cuts in": (-1.5, 9.0, 3.6, -1.2, 12.0, 2.5), "a person who walks into the lane": (12.0, 0.0, -3.0, 1.4, 0.6, 0.6)}.items():
        expect(driven(*other) < alone - 3.0, f"it does not brake for {what}: {driven(*other)} of {alone} m")


def test_the_answer_starts_where_the_vehicle_is_and_turns_with_the_path(evaluation):
    import policy_server
    import protocol
    from frames import yaw_of

    arc = [(20 * math.sin(0.1 * k), 20 - 20 * math.cos(0.1 * k)) for k in range(1, 5)]      # to the left
    poses = _curve()
    now, x, y, yaw = poses[-1]
    answer = _drive(policy_server.PolicyServer(_probe(lambda obs: arc), 2.0, 0.5), protocol, poses)
    got = [(p.timestamp_us - now, p.pose.vec.x, p.pose.vec.y) for p in answer.trajectory.poses]
    c, s = math.cos(yaw), math.sin(yaw)
    want = [(500_000 * k, x + c * a - s * b, y + s * a + c * b) for k, (a, b) in enumerate([(0.0, 0.0), *arc])]
    expect(np.allclose(got, want, atol=1e-4), f"{got} {want}")
    turns = [math.remainder(yaw_of(protocol.attitude_of(p.pose)) - yaw, 2 * math.pi) for p in answer.trajectory.poses]
    expect(np.allclose(turns, [0, 0.1, 0.2, 0.3, 0.4], atol=1e-3), f"{turns}")
    expect(json.loads(answer.debug_info.unstructured_debug_info)["plan_s"] >= 0 and not answer.terminate_session, f"{answer}")


@pytest.mark.parametrize("reason, plan", [
    ("plan_failed", lambda obs: 1 / 0), ("no_plan", lambda obs: None), ("short_plan", lambda obs: [(1.0, 0.0)] * 3),
    ("bad_plan", lambda obs: [(float("inf"), 0.0)] * obs.n_steps)])
def test_in_closed_loop_a_failed_policy_ends_the_drive_and_says_why(evaluation, reason, plan):
    import policy_server
    import protocol

    answer = _drive(policy_server.PolicyServer(_probe(plan), 4.0, 0.1), protocol, _curve())
    said = json.loads(answer.debug_info.unstructured_debug_info)
    expect(answer.terminate_session and said[protocol.FAULT] == reason, f"{answer} {said}")


def test_an_image_counts_from_the_moment_it_is_complete(evaluation):
    """AlpaSim's own policies take the end of the exposure. The start would be a picture from the future
    for a policy that asks at a time in between."""
    cv2 = pytest.importorskip("cv2")
    import policy_server
    import protocol

    poses, seen = _curve(), []
    now = poses[-1][0]
    server = policy_server.PolicyServer(_probe(lambda obs: seen.append(obs.sensors) or [(0.0, 0.0)] * obs.n_steps), 4.0, 0.1)

    def started(request, context, start=server.start_session):
        start(request, context)
        for end in (now, now - 100_000, now - 200_000):             # in any order
            data = cv2.imencode(".jpg", np.full((36, 64, 3), (0, 0, (now - end) // 1000), np.uint8))[1].tobytes()
            server.submit_image_observation(protocol.driver.RolloutCameraImage(
                session_uuid="s", camera_image=protocol.driver.RolloutCameraImage.CameraImage(
                    frame_start_us=end - 30_000, frame_end_us=end, image_bytes=data, logical_id="front")), context)

    server.start_session = started
    _drive(server, protocol, poses)
    times = [now - 200_000, now - 110_000, now - 10_000, now]
    expect(seen[0].frame_times("front", times) == [now - 200_000, now - 200_000, now - 100_000, now], "wrong image")
    colours = [image.reshape(-1, 3).mean(0) for image in seen[0].frames("front", times)]
    expect(np.allclose(colours, [[200, 0, 0], [200, 0, 0], [100, 0, 0], [0, 0, 0]], atol=3), f"not RGB: {colours}")
    expect(seen[0].frames("front", [now - 200_001, now]) == [], "an image that does not exist")


def test_each_decision_of_a_drive_has_a_seed_of_its_own(evaluation):
    import policy_server
    import protocol

    seen = []
    server = policy_server.PolicyServer(_probe(lambda obs: seen.append(obs.seed) or [(0.0, 0.0)] * obs.n_steps), 4.0, 0.1)
    for seed, n in ((7, 16), (7, 17), (7, 16), (8, 16), (0, 16)):
        _drive(server, protocol, _curve(n), seed=seed)
    expect(seen[0] == seen[2] and len(set(seen[:2] + seen[3:])) == 4 and seen[4] is None, f"{seen}")


def test_only_the_recorded_driver_gets_to_see_the_recording(evaluation):
    import policies
    import policy_server
    import protocol

    poses = _curve(60)
    now, x, y, yaw = poses[15]
    c, s = math.cos(yaw), math.sin(yaw)
    recorded = protocol.driver.GroundTruthRequest(session_uuid="s")
    recorded.ground_truth.timestamp_us = now
    for t, a, b, turn in poses:
        from frames import heading
        recorded.ground_truth.trajectory.poses.add(timestamp_us=t, pose=protocol.pose(
            (c * (a - x) + s * (b - y), c * (b - y) - s * (a - x), 0.0), heading(turn - yaw)))
    for policy, sees in ((policies.ReplayHuman(), True), (policies.Stationary(), False)):
        server = policy_server.PolicyServer(policy, 4.0, 0.1)
        start, server.start_session = server.start_session, lambda request, context, server=server: (
            start(request, context), server.submit_recording_ground_truth(recorded, context))
        if sees:
            answer = _drive(server, protocol, poses[:16])
            got = [(p.pose.vec.x, p.pose.vec.y) for p in answer.trajectory.poses]
            expect(np.allclose(got, [q[1:3] for q in poses[15:56]], atol=1e-3), f"{got[-1]} {poses[55]}")
        else:
            _drive(server, protocol, poses[:16])
            expect(server._sessions["s"].recorded is None, "a policy could read what happens next")


# ── the messages ─────────────────────────────────────────────────────────────────────────

def test_a_camera_survives_the_way_and_an_unknown_lens_is_refused(evaluation):
    import protocol
    from scenario import Camera

    where = {"position": (1.5, 0.25, 1.25), "rotation": (-0.5, 0.5, -0.5, 0.5)}
    for camera in (Camera("a", 1920, 1080, 960.0, 961.0, 950.0, 541.0, **where),
                   Camera("b", 640, 360, 320.0, 321.0, 319.0, 181.0, **where, distortion=(0.1, -0.05, 0.01)),
                   Camera("c", 640, 360, 320.0, 321.0, 319.0, 181.0, **where, distortion=(0.1, 0, 0, 0, 0, 0, 0.001, 0.002)),
                   Camera("d", 1920, 1080, 500.0, 501.0, 950.0, 541.0, **where, model="fisheye", distortion=(0.1, 0.2, 0.3, 0.4, 1.5)),
                   Camera("f", 1920, 1080, 944.0, 944.0, 954.0, 757.0, **where, model="ftheta", distortion=(0.0007, 0.007, -0.043, 0.016)),
                   Camera("g", 1920, 1080, 472.0, 944.0, 477.0, 757.0, **where, model="ftheta", distortion=(0.0007, 0.007, -0.043, 0.016)),
                   Camera("h", 1920, 1080, 944.0, 944.0, 954.0, 757.0, **where, model="ftheta")):
        got = protocol.camera_of(protocol.camera_message(camera))
        expect(got == dataclasses.replace(camera, distortion=got.distortion) and got.distortion == pytest.approx(camera.distortion), f"{got} is not {camera}")
    with pytest.raises(ValueError, match="kannala"):
        protocol.camera_message(Camera("e", 1, 1, 1, 1, 1, 1, **where, model="kannala"))


def test_a_simulator_may_describe_nvidias_lens_in_other_ways(evaluation):
    """AlpaSim's messages have a polynomial for each direction, and a matrix for images that were stretched or skewed."""
    import cameras
    import protocol
    from scenario import Camera

    camera = Camera("f", 1920, 1080, 944.0, 944.0, 954.0, 757.0, (1.5, 0.25, 1.25), (-0.5, 0.5, -0.5, 0.5), "ftheta", (0.0007, 0.007, -0.043, 0.016))
    seen = np.array([[0.4, 0.2, 1.0], [-0.9, 0.1, 1.0], [0.0, -0.3, 1.0]])
    angle = np.linspace(0.0, 1.4, 500)
    far = np.linalg.norm(cameras.pixels(camera, np.stack([np.sin(angle), 0 * angle, np.cos(angle)], 1)) - (camera.cx, camera.cy), axis=1)
    powers = range(1, 6)
    back = np.linalg.lstsq(np.stack([(far / 1000) ** n for n in powers], 1), angle, rcond=None)[0] / [1000.0 ** n for n in powers]
    message = protocol.camera_message(camera)
    lens = message.intrinsics.ftheta_param
    lens.reference_poly = lens.PIXELDIST_TO_ANGLE
    lens.pixeldist_to_angle_poly.extend([0.0, *back])
    lens.angle_to_pixeldist_poly[1] = 7.0                       # the one that does not count
    got = protocol.camera_of(message)
    expect(np.abs(cameras.pixels(got, seen) - cameras.pixels(camera, seen)).max() < 1.0, f"{got}")
    message = protocol.camera_message(camera)
    message.intrinsics.ftheta_param.linear_cde.linear_c = 0.0   # not said
    expect(protocol.camera_of(message).fx == 944.0, "without the matrix, nothing is stretched")
    message.intrinsics.ftheta_param.linear_cde.linear_d = 0.01
    got = protocol.camera_of(message)
    expect(math.isnan(got.fx) and np.isnan(cameras.pixels(got, seen)).any(1).all(), "a skewed image is taken for one that is not")


def test_the_messages_are_the_ones_of_alpasim(evaluation):
    """Copied without a change, so their field numbers are AlpaSim's. The hashes are of the files at the
    commit that proto/README.md names."""
    import provenance

    folder = LAKEHOUSE / "evaluation" / "proto" / "alpasim_grpc" / "v0"
    found = {f.name: provenance.file_hash(str(f))[:16] for f in sorted(folder.glob("*.proto"))}
    expect(found == PROTO_FILES, f"{found}")


def test_the_server_side_keeps_to_python_3_8(evaluation):
    """Policies keep the Python they were published with. This finds newer syntax; OLD_PYTHON below runs it."""
    for name in SERVER_SIDE:
        source = (LAKEHOUSE / "evaluation" / f"{name}.py").read_text()
        ast.parse(source, name, feature_version=(3, 8))
        expect("from __future__ import annotations" in source, f"{name}: annotations are evaluated")


@pytest.mark.parametrize("old", [False, True])
def test_a_server_in_a_process_of_its_own(evaluation, tmp_path, old):
    """As the runner starts one. OLD_PYTHON names a Python 3.8 with numpy, grpcio and grpcio-tools."""
    import evaluator
    import policies
    import policy_client
    from synthetic import SyntheticAdapter

    python = os.environ.get("OLD_PYTHON") if old else None
    if old and not python:
        pytest.skip("OLD_PYTHON is not set")
    sc, local = SyntheticAdapter().load("bend-01"), policies.RouteIDM()
    with policy_client.served("policies:RouteIDM", python=python, wait_s=60) as address:
        remote = policy_client.RemotePolicy("route_idm", address)
        about = remote.about()
        expect(about["name"] == "route_idm" and about["weights"] == {} and len(about["code_sha256"]) == 64, f"{about}")
        expect(about["python"].startswith("3.8.") if old else True, f"{about}")
        rows = [evaluator.score_decision(p, sc, 9_000_000, horizon_s=4.0, dt_s=0.5) for p in (local, remote)]
        expect(rows[0]["status"] == "scored" and not _same(*rows), f"{rows}")
    with pytest.raises(policies.NoPlan):
        remote.about()
    with pytest.raises(RuntimeError, match="NoSuchPolicy"), policy_client.served("policies:NoSuchPolicy", wait_s=60):
        pass


def test_a_server_stops_with_the_process_that_started_it(evaluation, tmp_path):
    import subprocess
    import sys
    import time

    script = tmp_path / "start.py"
    script.write_text(
        "import os, sys\nsys.path.insert(0, sys.argv[1])\nimport policy_client\n"
        "with policy_client.served('policies:Stationary', wait_s=60) as address:\n"
        "    open(sys.argv[2], 'w').write(address)\n    os._exit(9)\n")       # as if it had been killed
    left = tmp_path / "address"
    done = subprocess.run([sys.executable, str(script), str(LAKEHOUSE / "evaluation"), str(left)], timeout=60)
    expect(done.returncode == 9, f"{done}")
    import policies
    import policy_client

    remote = policy_client.RemotePolicy("stationary", left.read_text())
    for _ in range(100):
        with contextlib.suppress(policies.NoPlan):
            remote.about()
            time.sleep(0.1)
            continue
        return
    raise AssertionError("the server is still there")

