"""The scoring rules of the evaluation, and the inputs that policies are given."""
import json
import math
import os
import shutil
import subprocess
import sys
import types

import pytest

from .contracts import LAKEHOUSE, expect

CAR = (4.87, 2.12)          # length and width of the ego
REAR = 1.4 - 4.87 / 2       # its rear bumper, seen from the rear axle, which is its pose
S = 1_000_000               # microseconds


def _car(track, x, y=0.0, yaw=0.0, length=4.5, width=1.9, label="car", times=range(-20, 60)):
    """A track sampled at 10 Hz. x and y are metres, or functions of the time in seconds."""
    from scenario import AgentBox

    at = lambda v, t: v(t) if callable(v) else v
    return {track: [AgentBox(i * S // 10, track, at(x, i / 10), at(y, i / 10), yaw, length, width,
                             label) for i in times]}


def _plan(points, dt=0.5):
    """Waypoints of a plan that starts at the origin at t = 0, heading east."""
    from metrics import Pose, vehicle_headings

    yaws = vehicle_headings([(0.0, 0.0)] + points, start_heading=0.0)
    return [Pose(int((k + 1) * dt * S), x, y, yaw)
            for k, ((x, y), yaw) in enumerate(zip(points, yaws))]


def _start():
    from metrics import Pose

    return Pose(0, 0.0, 0.0, 0.0)


def test_the_nearest_state_is_the_one_that_a_look_at_all_of_them_finds(evaluation):
    import random

    from scenario import EgoState, nearest

    expect(nearest([], 5) is None, "there is none")
    for seed in range(200):
        pick = random.Random(seed)
        times = sorted(pick.randrange(60) for _ in range(pick.randrange(1, 12)))        # some of them twice
        states = [EgoState(t, i, 0.0, 0.0, 0.0, 0.0) for i, t in enumerate(times)]
        for t in range(-3, 64):
            expect(nearest(states, t) is min(states, key=lambda e: abs(e.t_us - t)), f"{times} at {t}")


@pytest.mark.parametrize("where", [3.75, 11.25, 56.25], ids=["before-the-first", "between", "last"])
def test_contact_between_two_waypoints_counts(evaluation, where):
    from metrics import no_collision

    # 15 m/s: 7.5 m between two waypoints, and the car itself is 4.87 m long
    plan = _plan([(7.5 * (k + 1), 0.0) for k in range(8)])
    walker = _car("walker", where, length=0.5, width=0.5, label="person")
    score, why = no_collision(plan, walker, *CAR, _start())
    expect(score == 0.0 and why.get("collision_track") == "walker" and why.get("collision_vru"),
           f"a pedestrian {where} m ahead was driven over unnoticed: {score}, {why}")
    beside = _car("walker", where, y=2.0, length=0.5, width=0.5, label="person")
    expect(no_collision(plan, beside, *CAR, _start())[0] == 1.0, "a pedestrian beside the road")


def test_the_earliest_contact_is_reported(evaluation):
    from metrics import no_collision

    plan = _plan([(5.0 * (k + 1), 0.0) for k in range(8)])
    agents = {**_car("far", 30.0), **_car("near", 15.0)}
    score, why = no_collision(plan, agents, *CAR, _start())
    expect(score == 0.0 and why["collision_track"] == "near" and why["collision_t_us"] < 1.2 * S,
           f"{why}")


@pytest.mark.parametrize("speed", [2, 6, 10, 14, 25])
def test_a_strike_from_behind_never_counts(evaluation, speed):
    from metrics import mf_pdms

    standing = _plan([(0.0, 0.0)] * 8)
    # first contact 0.1 s, 0.3 s, ... after the decision; the plan ends after 4 s
    for tenth in range(1, 50, 2):
        gap = speed * (tenth / 10 + 0.03)
        # a car, and a bicycle that is all inside one step later; straight behind or to one side
        for length, y in ((4.5, 0.0), (1.8, 0.0), (4.5, -1.8), (1.8, 1.5)):
            follower = _car("follower", lambda t: speed * t - gap + REAR - length / 2, y=y, length=length)
            got = mf_pdms(standing, standing, [_start()], follower, *CAR, center=1.4)
            expect(got["nc"] == 1.0 and got["ttc"] == 1.0,
                   f"{length} m long, {y} m aside, {speed} m/s, contact after {tenth / 10} s: {got}")


def test_a_wavering_plan_does_not_back_up(evaluation):
    """A plan to stand still that is some centimetres wide, when a car runs into it."""
    from metrics import mf_pdms

    for size in (0.03, 0.06, 0.1):
        for turn in range(8):
            plan = _plan([(size * math.cos(1 + 2.2 * k + turn), size * math.sin(1 + 2.2 * k + turn))
                          for k in range(8)])
            for tenth in range(3, 40, 4):
                follower = _car("follower", lambda t: 3.0 * (t - tenth / 10) - (CAR[0] + 4.5) / 2)
                got = mf_pdms(plan, plan, [_start()], follower, *CAR)
                expect(got["nc"] == 1.0 and got["ttc"] == 1.0,
                       f"{size} m around the spot, contact after {tenth / 10} s: {got}")


def _drive(plan, track, speed=0.0):
    """The scores of `plan`, a function of the seconds since the decision, for a car that
    drives east at `speed`, with one other track."""
    import evaluator
    from scenario import EgoState, Scenario

    ego = [EgoState(i * S // 100, speed * i / 100, 0.0, 0.0, speed, 0.0) for i in range(2000)]
    policy = types.SimpleNamespace(
        name="probe", plan=lambda obs: [plan(obs.dt_s * (k + 1)) for k in range(obs.n_steps)])
    return evaluator.evaluate_scenario(policy, Scenario(
        "clip", "synthetic", ego, track, ego_length=4.87, ego_width=2.12, ego_center=1.4))


@pytest.mark.parametrize("speed", [0.4, 1.5, 6.0])
def test_a_plan_that_backs_into_something_is_to_blame(evaluation, speed):
    whole = range(0, 200)
    person = _car("person", REAR - 0.3 - 0.9 * speed, length=0.6, width=0.6, label="person", times=whole)
    got = _drive(lambda t: (-speed * t, 0.0), person)
    expect(got["nc"] == 0.0 and got["ttc"] == 0.0, f"backs into a standing person: {got}")
    # in moving traffic, with a car that keeps its distance to the recorded drive
    follower = _car("follower", lambda t: 10.0 * t + REAR - 5.0 - 2.25, times=whole)
    got = _drive(lambda t: (-speed * t, 0.0), follower, speed=10.0)
    expect(got["nc"] == 0.0 or speed < 1.0, f"backs into the traffic behind it: {got}")
    # does not get there within the 4 s of the plan, but would half a second later
    person = _car("person", REAR - 0.3 - 4.5 * speed, length=0.6, width=0.6, label="person", times=whole)
    got = _drive(lambda t: (-speed * t, 0.0), person)
    expect(got["nc"] == 1.0 and got["ttc"] == 0.0, f"half a second before it hits the person: {got}")
    # close to the bumper, the plan has hardly gone back at the contact
    for gap in (0.02, 0.1, 0.2, 0.25, 0.3, 0.36):
        for length, width in ((0.6, 0.6), (4.5, 1.9)):
            near = _car("near", REAR - gap - length / 2, length=length, width=width, times=whole)
            got = _drive(lambda t: (-speed * t, 0.0), near)
            expect(got["nc"] == 0.0 and got["ttc"] == 0.0, f"{length} m long, {gap} m behind the bumper: {got}")


@pytest.mark.parametrize("gap", [0.05, 0.2, 0.4, 0.6, 1.0])
def test_a_plan_that_turns_back_into_the_car_behind_it_is_to_blame(evaluation, gap):
    """The plan rolls forward for a second, then back. The car behind has closed up."""
    from metrics import mf_pdms

    for what, way in (("1 m forward", lambda t: t * (2.0 - t)),
                      ("3 m forward, slowly back", lambda t: 3.0 * t if t < 1 else 4.0 - t)):
        plan = _plan([(way(0.5 * (k + 1)), 0.0) for k in range(8)])
        follower = _car("follower", lambda t: way(1.0) + REAR - gap - 2.25 + min(0.0, 3.0 * (t - 1.0)))
        got = mf_pdms(plan, plan, [_start()], follower, *CAR, center=1.4)
        expect(got["nc"] == 0.0 and got["ttc"] == 0.0,
               f"{what}, into a car {gap} m behind the turning point: {got}")


def test_a_plan_that_cuts_into_a_vehicle_beside_it_is_to_blame(evaluation):
    """The middle of a long vehicle can be behind the rear bumper while its front is not."""
    def to_the_side(side):
        return lambda t: (10.0 * t, side * 3.5 * (lambda f: 3 * f * f - 2 * f ** 3)(min(1.0, t / 3)))

    for length, middle in ((32.0, 12.0), (25.0, 8.0), (25.0, 9.5), (18.0, 5.5), (18.0, 2.0), (12.0, 1.0),
                           (4.5, 0.5)):
        beside = _car("beside", lambda t: 10.0 * t + REAR - middle, y=3.5, length=length, width=2.5,
                      times=range(0, 200))
        got = _drive(to_the_side(1), beside, speed=10.0)
        expect(got["nc"] == 0.0 and got["ttc"] == 0.0, f"cuts into a vehicle of {length} m: {got}")
        got = _drive(to_the_side(-1), beside, speed=10.0)
        expect(got["nc"] == 1.0 and got["ttc"] == 1.0, f"goes to the other side: {got}")


@pytest.mark.parametrize("length, width", [(1.8, 0.6), (4.5, 1.9), (9.0, 2.5)], ids=["bicycle", "car", "lorry"])
def test_who_crosses_behind_the_ego_is_told_from_who_hits_its_side(evaluation, length, width):
    from metrics import mf_pdms

    for speed in (0.1, 0.0):                                # it creeps, or it stands
        plan = _plan([(speed * (k + 1) / 2, 0.0) for k in range(8)])
        # so much of the ego's side, from the rear bumper on, is in the way of the other one
        for in_its_way, counts in ((0.1, False), (0.25, False), (0.35, True), (0.9, True), (2.0, True)):
            for side in (-1, 1):
                crossing = _car("crossing", lambda t: REAR + in_its_way - width / 2 + speed * t,
                                y=lambda t: side * (20.0 - 10.0 * t), yaw=-side * math.pi / 2, length=length, width=width)
                got = mf_pdms(plan, plan, [_start()], crossing, *CAR, center=1.4)
                good = float(not (counts and speed))
                expect(got["nc"] == good and got["ttc"] == good,
                       f"{speed} m/s, and {in_its_way} m of the ego's side are in its way: {got}")


def test_a_motorbike_that_is_under_the_ego_within_one_step_hits_its_side(evaluation):
    """At 25 m/s it is 2.5 m beside the ego, and a tenth of a second later straight behind its pose."""
    from metrics import mf_pdms

    creeping = _plan([(0.05 * (k + 1), 0.0) for k in range(8)])
    crossing = _car("crossing", lambda t: REAR + 0.5 + 0.1 * t, y=lambda t: 50.0 - 25.0 * t, yaw=-math.pi / 2,
                    length=2.2, width=0.8)
    got = mf_pdms(creeping, creeping, [_start()], crossing, *CAR, center=1.4)
    expect(got["nc"] == 0.0 and got["ttc"] == 0.0, f"{got}")


@pytest.mark.parametrize("length, width, across", [(1.8, 0.6, True), (4.5, 1.9, True), (1.8, 0.6, False)],
                         ids=["bicycle from the side", "car from the side", "bicycle from the front"])
def test_who_runs_into_a_standing_ego_is_to_blame(evaluation, length, width, across):
    """A replayed road user cannot stop for a vehicle that has let it pass. nuPlan and NAVSIM have the same rule."""
    from metrics import mf_pdms

    front = 1.4 + CAR[0] / 2

    def judged(way, at):                                    # contact after `at` seconds, a little earlier or later
        plan = _plan([(way((k + 1) / 2), 0.0) for k in range(8)])
        if across:
            other = _car("other", way(at) + front - 1.0, y=lambda t: 4.0 * (at - t) + CAR[1] / 2 + length / 2, yaw=-math.pi / 2,
                         length=length, width=width)
        else:
            other = _car("other", lambda t: way(at) + front + length / 2 + 4.0 * (at - t), y=0.5, yaw=math.pi,
                         length=length, width=width)
        got = mf_pdms(plan, plan, [_start()], other, *CAR, center=1.4)
        return got["nc"], got["ttc"]

    def stops(t):                                           # from 5 m/s, within two seconds
        return 5.0 * min(t, 2.0) - 1.25 * min(t, 2.0) ** 2

    expect(judged(stops, 3.55) == (1.0, 1.0), f"it has long been standing: {judged(stops, 3.55)}")
    expect(judged(stops, 2.35) == (1.0, 0.0), f"it has stopped in the last moment: {judged(stops, 2.35)}")
    expect(judged(stops, 1.25) == (0.0, 0.0), f"it is still rolling: {judged(stops, 1.25)}")
    expect(judged(lambda t: max(0.0, t - 2.0), 3.25) == (0.0, 0.0), "it stood, and drove off just then")
    expect(judged(lambda t: 0.024 * t, 3.55) == (1.0, 1.0), "a drift that nobody would call driving")
    expect(judged(lambda t: 0.1 * t, 3.55) == (0.0, 0.0), "it creeps")


FOLLOWERS = [(4.5, 1.9, 0.0, 8), (12.0, 2.5, 0.0, 8), (12.0, 2.5, 1.0, 8), (18.0, 2.55, 0.0, 15),
             (18.0, 2.55, 1.0, 15), (0.6, 0.6, 1.1, 8), (1.8, 0.6, 1.1, 8), (2.2, 0.8, 1.1, 8)]
# each with its length, its width, how far aside it is and the tightest bend, in metres


@pytest.mark.parametrize("length, width, aside, radius",
                         [(*kind, side * radius) for *kind, tightest in FOLLOWERS
                          for radius in (8.0, 15.0, 40.0) if radius >= tightest for side in (-1, 1)])
def test_a_strike_from_behind_in_a_bend_does_not_count(evaluation, radius, length, width, aside):
    """Both drive on the same circle, or a little `aside` of it, and the ego brakes. The other
    one hits it at an angle, a bus with a corner that has passed the line of the ego's bumper
    before, a bicycle at the corner of the ego."""
    from metrics import Pose, mf_pdms
    from scenario import AgentBox

    def on_the_circle(way):
        return radius * math.sin(way / radius), radius * (1 - math.cos(way / radius)), way / radius

    plan = [Pose((k + 1) * S // 2, *on_the_circle(1.5 * (k + 1))) for k in range(8)]      # 3 m/s
    for gap in (0.3 * n for n in range(2, 25)):
        boxes = []
        for i in range(0, 60):
            x, y, yaw = on_the_circle(REAR - gap - length / 2 - 1.4 + 0.7 * i)              # 7 m/s
            boxes.append(AgentBox(i * S // 10, "follower", x + 1.4 * math.cos(yaw) - aside * math.sin(yaw),
                                  y + 1.4 * math.sin(yaw) + aside * math.cos(yaw), yaw, length, width, "car"))
        got = mf_pdms(plan, plan, [_start()], {"follower": boxes}, *CAR, center=1.4)
        expect(got["nc"] == 1.0 and got["ttc"] == 1.0,
               f"{gap:.1f} m behind on a radius of {radius} m: {got}")


def test_the_ego_still_answers_for_what_it_hits(evaluation):
    from metrics import mf_pdms, no_collision

    plan = _plan([(5.0 * (k + 1), 0.0) for k in range(8)])
    queue = _car("queue", 25.0)
    got = mf_pdms(plan, plan, [_start()], queue, *CAR)
    expect(got["nc"] == 0.0 and got["ttc"] == 0.0 and got["mf_pdms"] == 0.0, f"rear-ending: {got}")
    # a car that crosses in front of the ego and is hit in its side
    crossing = _car("crossing", 20.0, y=lambda t: 10.0 - 5.0 * t, yaw=-math.pi / 2)
    expect(no_collision(plan, crossing, *CAR, _start())[0] == 0.0, "a crossing car was driven into")


def test_contact_that_exists_before_the_plan_begins_does_not_count(evaluation):
    from metrics import mf_pdms

    plan = _plan([(1.0 * (k + 1), 0.0) for k in range(8)])
    touching = _car("touching", 4.0)        # overlaps the ego by 0.7 m at the decision time
    got = mf_pdms(plan, plan, [_start()], touching, *CAR)
    expect(got["nc"] == 1.0 and got["ttc"] == 1.0, f"{got}")


def test_the_ego_box_lies_around_the_vehicle(evaluation):
    """The recorded pose is the rear axle: 1.0 m to the rear bumper, 3.8 m to the front one."""
    import evaluator
    from scenario import EgoState, Scenario

    ego = [EgoState(i * S // 10, 0.0, 0.0, 0.0, 0.0, 0.0) for i in range(200)]
    whole = range(0, 200)
    policy = types.SimpleNamespace(name="creeping", plan=lambda obs: [(0.05 * (k + 1), 0.0) for k in range(obs.n_steps)])

    def score(agents):
        return evaluator.evaluate_scenario(policy, Scenario(
            "clip", "synthetic", ego, agents, ego_length=4.87, ego_width=2.12, ego_center=1.4))

    # a queue: the next car stands 0.9 m behind the rear bumper and 1 m before the front one
    queue = {**_car("back", -1.035 - 0.9 - 2.25, times=whole), **_car("front", 3.835 + 1.0 + 2.25, times=whole)}
    got = score(queue)
    expect(got["nc"] == 1.0 and got["ttc"] == 1.0, f"a normal queue: {got}")
    # a pedestrian walks into the bonnet, 3 m ahead of the rear axle
    walker = _car("walker", 3.0, y=lambda t: 5.0 - ((t + 0.05) % 2.0) * 3.0, length=0.4, width=0.4,
                  label="person", times=whole)
    expect(score(walker)["nc"] < 1.0, "the front of the car is not part of it")


def test_a_wavering_plan_does_not_turn_a_standing_car(evaluation):
    """Cars in both neighbouring lanes, and a policy whose stop is a few centimetres wide."""
    import evaluator
    from metrics import vehicle_headings
    from scenario import EgoState, Scenario

    whole = range(0, 200)
    ego = [EgoState(i * S // 10, 0.0, 0.0, 0.0, 0.0, 0.0) for i in whole]
    cars = {k: v for side in (-1, 1) for n in range(-2, 3)
            for k, v in _car(f"{side}:{n}", 1.4 + 6.5 * n, y=3.2 * side, times=whole).items()}
    scene = Scenario("clip", "synthetic", ego, cars, ego_length=4.87, ego_width=2.12, ego_center=1.4)
    for size in (0.03, 0.06, 0.1):
        for turn in range(8):
            points = [(size * math.cos(1 + 2.2 * k + turn), size * math.sin(1 + 2.2 * k + turn))
                      for k in range(8)]
            row = evaluator.evaluate_scenario(types.SimpleNamespace(name="p", plan=lambda obs: points), scene)
            expect(row["nc"] == 1.0, f"{size} m around the spot is a collision with the next lane")

    # real driving is not affected: a turn of 6 m radius, at a constant speed and braking in it
    for angles in ([0.2 * k for k in range(9)], [0.0, 0.5, 0.9, 1.2, 1.4, 1.5, 1.55, 1.55, 1.55]):
        got = vehicle_headings([(6 * math.sin(a), 6 * (1 - math.cos(a))) for a in angles], 0.0)
        expect(got == pytest.approx(angles[1:], abs=0.02), f"{got}, not {angles[1:]}")
    expect(vehicle_headings([(0, 0), (-1, 0), (-2, 0)], 0.0) == [0.0, 0.0], "turned round to back up")


def test_speeding_up_and_braking_have_their_own_limits(evaluation):
    from metrics import extended_comfort, history_comfort

    def path(speed, change):
        return _plan([(speed * t + change * t * t / 2, 0.0) for t in (0.5 * (k + 1) for k in range(8))])

    steady = path(10.0, 0.0)
    expect(extended_comfort(path(5.0, 3.2)) == 0.75, "3.2 m/s^2 is above the 2.40 for speeding up")
    expect(extended_comfort(path(5.0, 2.2)) == 1.0, "2.2 m/s^2 is within it")
    expect(extended_comfort(path(20.0, -3.2)) == 1.0, "braking with 3.2 m/s^2 is within 4.05")
    expect(extended_comfort(path(20.0, -4.6)) == 0.75, "braking with 4.6 m/s^2 is not")
    expect(history_comfort(path(5.0, 3.2), steady) == 0.75, "measured against a steady history")
    # the person at the wheel had sped up like that: no harsher than usual on this road
    expect(history_comfort(path(5.0, 3.2), path(5.0, 2.5)) == 1.0, "within 1.5 times the history")
    # but having braked hard is no licence to speed up hard
    expect(history_comfort(path(5.0, 3.2), path(20.0, -3.9)) == 0.75, "the other sign counted")


def _road(speed=10.0):
    """20 s on an empty road at a constant speed, with one car far away."""
    from scenario import EgoState, Scenario

    ego = [EgoState(i * S // 10, speed * i / 10, 0.0, 0.0, speed, 0.0) for i in range(200)]
    return Scenario("clip", "synthetic", ego, _car("far", 5000.0, times=range(200)))


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_a_plan_that_is_not_finite_is_recorded_and_not_scored(evaluation, bad):
    import evaluator

    calls = []

    def plan(obs):
        calls.append(obs.t0_us)
        points = [(5.0 * (k + 1), 0.0) for k in range(obs.n_steps)]
        if len(calls) == 2:
            points[3] = (20.0, bad)
        return points

    dropped = []
    row = evaluator.evaluate_scenario(types.SimpleNamespace(name="probe", plan=plan), _road(), dropped)
    expect(row["n_decisions"] == 2 and row["nc"] == 1.0, f"scored as a collision: {row}")
    expect(len(dropped) == 1 and dropped[0]["t0_us"] == calls[1] and "finite" in dropped[0]["detail"],
           f"not on record: {dropped}")
    expect(row["evaluator_version"] == evaluator.EVALUATOR_VERSION, "the row does not say what scored it")


def _observation(agents, t0=4 * S, speed=10.0, **extra):
    from scenario import EgoState, Observation

    ego = [EgoState(i * S // 10, speed * (i / 10 - t0 / S), 0.0, 0.0, speed, 0.0) for i in range(t0 * 10 // S + 1)]
    past = {k: [b for b in track if b.t_us <= t0] for k, track in agents.items()}
    return Observation("clip", "synthetic", t0, ego, {k: v for k, v in past.items() if v},
                       *CAR, horizon_s=4.0, dt_s=0.5, **extra)


def test_the_car_follower_reacts_to_cars_that_are_there(evaluation):
    from policies import ReactiveIDM

    follow = ReactiveIDM().plan
    free = follow(_observation({}))
    # last seen 1 s before the decision, 12 m ahead at that time
    gone = follow(_observation(_car("gone", 12.0, times=range(0, 31))))
    expect(gone == free, "braked for a car that is no longer tracked")
    here = follow(_observation(_car("here", 12.0, times=range(0, 41))))
    expect(here[-1][0] < free[-1][0] - 5.0, "did not brake for the car ahead")
    # the same car is 1.4 m closer to the bumper when the pose is the rear axle
    axle = follow(_observation(_car("here", 12.0, times=range(0, 41)), ego_center=1.4))
    expect(axle[-1][0] < here[-1][0], "the gap is not measured from the front bumper")


# --- what the adapter reads ----------------------------------------------------------------------
CLIP = "aaaaaaaa-0000-4000-8000-000000000001"
FRONT, LIDAR = "camera_front_wide_120fov", "lidar_top_360fov"


def _northbound(root, clip=CLIP, speed=8.0, gain=1.5):
    """A recording of a car that heads north and speeds up: every column in the world frame."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    folder = root / "labels/egomotion/egomotion.chunk_0001"
    folder.mkdir(parents=True, exist_ok=True)
    t = [i / 10 for i in range(200)]
    n, half = len(t), math.sqrt(0.5)
    pq.write_table(pa.table({
        "timestamp": [round(v * S) for v in t], "x": [3.0] * n, "z": [0.0] * n,
        "y": [speed * v + gain * v * v / 2 for v in t],
        "qx": [0.0] * n, "qy": [0.0] * n, "qz": [half] * n, "qw": [half] * n,
        "vx": [0.0] * n, "vy": [speed + gain * v for v in t], "vz": [0.0] * n,
        "ax": [0.0] * n, "ay": [gain] * n, "az": [0.0] * n}), folder / f"{clip}.egomotion.parquet")


def _adapter(root, monkeypatch):
    pytest.importorskip("pyarrow")
    import adapters

    monkeypatch.setattr(adapters.NvidiaAdapter, "_CLIP_CACHE", str(root / "clip_list.json"))
    return adapters.NvidiaAdapter(str(root))


def test_velocity_and_acceleration_are_read_in_the_frame_they_are_stored_in(
        tmp_path, evaluation, monkeypatch):
    _northbound(tmp_path)
    ego = _adapter(tmp_path, monkeypatch).load(CLIP).ego
    for a, b in zip(ego[50:60], ego[51:61]):
        dt = (b.t_us - a.t_us) / S
        moved = ((b.x - a.x) / dt, (b.y - a.y) / dt)
        expect(math.dist(moved, (a.vx, a.vy)) < 0.2, f"moves with {moved}, velocity ({a.vx}, {a.vy})")
    expect(math.dist((ego[50].ax, ego[50].ay), (1.5, 0.0)) < 1e-9,
           f"speeding up is ({ego[50].ax}, {ego[50].ay}) in the vehicle's frame")

    # what DiffusionDrive is told: command, then speed and acceleration, forward and left
    from policy_diffusiondrive import DiffusionDrivePolicy

    policy = DiffusionDrivePolicy.__new__(DiffusionDrivePolicy)
    policy._torch = types.SimpleNamespace(tensor=lambda v, dtype=None: v, float32=None)
    status = policy._status(types.SimpleNamespace(ego_state=ego[50]))
    expect(status[4:] == pytest.approx([8.0 + 1.5 * 5.0, 0.0, 1.5, 0.0], abs=1e-9), f"status {status}")


def test_the_vehicle_box_comes_from_the_calibration(tmp_path, evaluation, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    other = CLIP[:-1] + "2"
    for clip in (CLIP, other):
        _northbound(tmp_path, clip)
    folder = tmp_path / "calibration/vehicle_dimensions"
    folder.mkdir(parents=True)
    name = folder / "vehicle_dimensions.chunk_0001.parquet"
    columns = {"clip_id": [CLIP], "length": [5.1], "width": [2.0], "rear_axle_to_bbox_center": [1.55]}
    pq.write_table(pa.table(columns), name)
    box = lambda clip: (lambda s: (s.ego_length, s.ego_width, s.ego_center))(
        _adapter(tmp_path, monkeypatch).load(clip))
    expect(box(CLIP) == (5.1, 2.0, 1.55), f"{box(CLIP)}")
    length, width, center = box(other)          # no row: the usual car, not one centred on its axle
    expect((length, width) == CAR and 1.0 < center < 1.7, f"{box(other)}")
    del columns["rear_axle_to_bbox_center"]     # a file without that column can still be read
    pq.write_table(pa.table(columns), name)
    expect(box(CLIP)[:2] == (5.1, 2.0) and 1.0 < box(CLIP)[2] < 1.7, f"{box(CLIP)}")


def test_the_lidar_cloud_is_in_the_vehicle_frame(tmp_path, evaluation):
    np = pytest.importorskip("numpy")
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    draco = pytest.importorskip("DracoPy")
    from adapters import NvidiaSensorReader

    folder = tmp_path / "lidar" / LIDAR / f"{LIDAR}.chunk_0001"
    folder.mkdir(parents=True)
    # in the sensor's frame: 1.2 m above the road and on it, seen from 1.9 m up
    seen = np.array([[10.0, 2.0, -0.7], [10.0, 2.0, -1.9], [-4.0, -1.0, -1.9]])
    pq.write_table(pa.table({"spin_end_timestamp": [100_000],
                             "draco_encoded_pointcloud": [draco.encode(seen, quantization_bits=20)]}),
                   folder / f"{CLIP}.{LIDAR}.parquet")
    reader = NvidiaSensorReader(str(tmp_path), CLIP, "0001", 130_000)
    with pytest.raises(RuntimeError, match="sensor_extrinsics"):
        reader.lidar(130_000)

    folder = tmp_path / "calibration/sensor_extrinsics"
    folder.mkdir(parents=True)
    half = math.sqrt(0.5)       # mounted a quarter turn to the left, 1.1 m ahead of the rear axle
    rows = [{"clip_id": CLIP, "sensor_name": name, "qx": 0.0, "qy": 0.0, "qz": half, "qw": half,
             "x": x, "y": 0.0, "z": 1.9} for name, x in ((FRONT, 9.0), (LIDAR, 1.1))]
    pq.write_table(pa.Table.from_pylist(rows), folder / "sensor_extrinsics.chunk_0001.parquet")
    cloud = reader.lidar(130_000)
    expected = np.array([[1.1 - 2.0, 10.0, 1.2], [1.1 - 2.0, 10.0, 0.0], [1.1 + 1.0, -4.0, 0.0]])
    order = lambda a: a[np.lexsort(np.round(a, 1).T)]
    expect(cloud.dtype == np.float32 and np.allclose(order(cloud), order(expected), atol=0.01),
           f"{cloud}")


def test_a_frame_that_cannot_be_decoded_is_an_error(tmp_path, evaluation):
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from adapters import NvidiaSensorReader

    folder = tmp_path / "camera" / FRONT / f"{FRONT}.chunk_0001"
    folder.mkdir(parents=True)
    video = cv2.VideoWriter(str(folder / f"{CLIP}.{FRONT}.mp4"), cv2.VideoWriter_fourcc(*"mp4v"), 30, (64, 64))
    for _ in range(3):
        video.write(np.full((64, 64, 3), 200, np.uint8))
    video.release()
    pq.write_table(pa.table({"timestamp": [i * 33_333 for i in range(6)], "frame_index": list(range(6))}),
                   folder / f"{CLIP}.{FRONT}.timestamps.parquet")
    reader = NvidiaSensorReader(str(tmp_path), CLIP, "0001", 170_000)
    expect(reader.frames(FRONT, [66_666])[0].mean() > 150, "a good frame")
    with pytest.raises(RuntimeError, match="cannot be decoded"):
        reader.frames(FRONT, [66_666, 150_000])     # the file ends after three of six frames


def test_the_clip_list_is_kept_per_dataset(tmp_path, evaluation, monkeypatch):
    full, slice_, empty = (tmp_path / name for name in ("full", "slice", "empty"))
    ids = [f"{c * 8}-0000-4000-8000-000000000001" for c in "abc"]
    for clip in ids:
        _northbound(full, clip)
    _northbound(slice_, ids[1])
    empty.mkdir()
    cache = tmp_path / "clip_list.json"
    cache.write_text(json.dumps(["from-another-root"]))     # the form without a root
    import adapters

    monkeypatch.setattr(adapters.NvidiaAdapter, "_CLIP_CACHE", str(cache))
    listed = lambda root: list(adapters.NvidiaAdapter(str(root)).list_clips())
    expect(listed(empty) == [], f"{listed(empty)}")
    expect(listed(full) == ids and listed(slice_) == ids[1:2], f"{listed(full)}, {listed(slice_)}")
    _northbound(empty, ids[0])      # the dataset is mounted now
    expect(listed(empty) == ids[:1], "an empty answer was remembered")
    _northbound(full, "dddddddd-0000-4000-8000-000000000001")
    expect(listed(full) == ids, "the list was read from the disk again")
    expect(not list(tmp_path.glob("*.tmp")), "a temporary file was left")


def test_the_slice_that_was_fetched_last_is_evaluated(tmp_path, evaluation, monkeypatch):
    """cluster/fetch_slice.sbatch writes down which clips under the root belong to its slice."""
    ids = [f"{c * 8}-0000-4000-8000-000000000001" for c in "abc"]
    for clip in ids:                            # the first one is from an earlier slice
        _northbound(tmp_path / "av_root", clip)
    job = (LAKEHOUSE / "evaluation/cluster/fetch_slice.sbatch").read_text()
    job = job[job.index("json.dump("):job.index('print(">>> SLICE READY"')]
    monkeypatch.setenv("SLICE_CLIPS", str(tmp_path / "clip_list.json"))
    exec(job, {"json": json, "_os": os, "ROOT": str(tmp_path / "av_root"), "man": {"clips": ids[1:]},
               "E": str(tmp_path)})
    listed = list(_adapter(tmp_path / "av_root", monkeypatch).list_clips())
    expect(listed == ids, f"without the list: {listed}")
    import adapters

    monkeypatch.setattr(adapters.NvidiaAdapter, "_CLIP_CACHE", str(tmp_path / "clip_list.json"))
    listed = list(adapters.NvidiaAdapter(str(tmp_path / "av_root")).list_clips())
    expect(listed == ids[1:], f"the evaluation takes {listed}")


def test_the_evaluation_stops_without_the_list_of_withdrawn_clips(tmp_path):
    pytest.importorskip("pyarrow")
    alone = tmp_path / "eval"           # as in a container that mounts evaluation/ only
    alone.mkdir()
    for source in (LAKEHOUSE / "evaluation").glob("*.py"):
        shutil.copy(source, alone)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    call = [sys.executable, "-c", "import adapters; adapters.get_adapter(root='/nowhere')"]
    run = subprocess.run(call, cwd=alone, env=env, capture_output=True, text=True)
    expect(run.returncode != 0 and "withdrawn_clips.csv" in run.stderr, run.stderr[-600:])
    # the two files are enough
    (tmp_path / "nvidia_ingestion").mkdir()
    for name in ("withdrawn.py", "withdrawn_clips.csv"):
        shutil.copy(LAKEHOUSE / "nvidia_ingestion" / name, tmp_path / "nvidia_ingestion")
    run = subprocess.run(call, cwd=alone, env=env, capture_output=True, text=True)
    expect(run.returncode == 0, run.stderr[-600:])


def test_the_evaluation_stops_without_the_sheets(tmp_path):
    """They say which cameras a policy knows. Without them it would get the images of others, or none."""
    pytest.importorskip("pyarrow")
    pytest.importorskip("yaml")
    alone = tmp_path / "evaluation"
    alone.mkdir()
    for source in (LAKEHOUSE / "evaluation").glob("*.py"):
        shutil.copy(source, alone)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    call = [sys.executable, "run_eval.py", "--dataset", "synthetic", "--policy", "constant_velocity", "--limit", "1", "--out", str(tmp_path / "out.parquet")]
    run = subprocess.run(call, cwd=alone, env=env, capture_output=True, text=True)
    expect(run.returncode != 0 and "Copy the folder registry/ as well" in run.stderr and not (tmp_path / "out.parquet").exists(), run.stderr[-600:])
    shutil.copytree(LAKEHOUSE / "evaluation/registry", alone / "registry")
    run = subprocess.run(call, cwd=alone, env=env, capture_output=True, text=True)
    expect(run.returncode == 0 and (tmp_path / "out.parquet").exists(), run.stderr[-600:])


# --- results on disk -----------------------------------------------------------------------------
def test_runs_of_different_versions_are_not_compared(tmp_path, evaluation, monkeypatch, capsys):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import compare_runs

    def run(name, score, **extra):
        rows = [{"clip_id": f"clip-{i}", "policy": name, "dataset": "d", "horizon_s": 4.0, "dt_s": 0.5,
                 "decision_ids": [f"clip-{i}:decision:1:a"], "mf_pdms": score, "nc": 1.0, "ttc": 1.0,
                 "ep": 1.0, "hc": 1.0, "ec": 1.0, **extra} for i in range(3)]
        path = tmp_path / f"{name}.parquet"
        pq.write_table(pa.Table.from_pylist(rows), path)
        return str(path)

    def compare(a, b):
        monkeypatch.setattr(sys, "argv", ["compare_runs", a, b])
        compare_runs.main()
        return capsys.readouterr().out

    old, new = run("old", 0.6), run("new", 0.8, evaluator_version=2)
    out = compare(old, new)
    expect("0/3 shared clips" in out and "different versions" in out and "better" not in out, out)
    expect("3/3 shared clips" in compare(new, run("new2", 0.7, evaluator_version=2)), "same version")
    expect("3/3 shared clips" in compare(old, run("old2", 0.7)), "two old files")


def test_a_failed_safety_copy_does_not_end_the_run(tmp_path, evaluation, monkeypatch, capsys):
    pq = pytest.importorskip("pyarrow.parquet")
    import adapters
    import run_eval

    clips = [f"clip-{i}" for i in range(6)]

    def load(clip):
        scene = _road()
        scene.clip_id = clip
        return scene

    monkeypatch.setattr(adapters, "get_adapter", lambda name: types.SimpleNamespace(
        name="synthetic", list_clips=lambda: clips, load=load))
    out = tmp_path / "results.parquet"
    write, full = pq.write_table, []

    def disk_is_full(table, where, *args, **kwargs):
        if str(where).endswith(".partial.tmp") and len(full) < 3:
            full.append(where)
            raise OSError(28, "No space left on device")
        return write(table, where, *args, **kwargs)

    monkeypatch.setattr(pq, "write_table", disk_is_full)
    dump = json.dump
    monkeypatch.setattr(run_eval.json, "dump", lambda rows, fh, **kw: (
        dump(rows, fh, **kw) if not str(fh.name).endswith(".partial.tmp") or len(full) > 2
        else (_ for _ in ()).throw(OSError(28, "No space left on device"))))
    argv = ["run_eval", "--policy", "constant_velocity", "--out", str(out), "--checkpoint-s"]
    monkeypatch.setattr(sys, "argv", argv + ["0.0001"])
    run_eval.main()
    expect(len(full) == 3, f"the fault did not happen: {full}")
    expect(pq.read_table(out).num_rows == 6, "clips are missing")
    expect("the run goes on" in capsys.readouterr().out, "the failure was not reported")
    expect(sorted(p.name for p in tmp_path.iterdir()) == ["results.parquet", "results.runmeta.json"],
           f"{sorted(p.name for p in tmp_path.iterdir())}")

    # neither form can be written: the error is passed on and no half file stays
    full.clear()
    with pytest.raises(OSError):
        run_eval._write_rows([{"a": 1}], str(tmp_path / "x.parquet.partial"))
    expect(not list(tmp_path.glob("x.*")), f"{list(tmp_path.glob('x.*'))}")

    # a run too short to save anything does not delete what a killed one left, and mentions it
    left = [tmp_path / name for name in ("results.parquet.partial", "results.json.partial")]
    for path in left:
        path.write_text("thousands of clips")
    monkeypatch.setattr(sys, "argv", argv + ["0"])
    capsys.readouterr()
    run_eval.main()
    said = capsys.readouterr().out
    expect(all(path.exists() and str(path) in said for path in left), f"earlier results: {said}")
