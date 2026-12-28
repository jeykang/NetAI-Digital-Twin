"""The input check of a policy passes those that read what they are given as it is meant, and rejects each of the usual mistakes."""
import dataclasses
import json
import math
import random
import re

import pytest

from . import networks
from .contracts import LAKEHOUSE, expect

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")
pytest.importorskip("yaml")

RULES = ("stationary", "constant_velocity", "constant_turn_rate", "reactive_idm", "route_idm", "image_follower", "image_follower_nuplan")
replace = dataclasses.replace


def _check(policy, sheet, dataset="synthetic", **more):
    import check_policy
    import registry

    sheet = {**(registry.policy(sheet) if isinstance(sheet, str) else sheet)}
    asked = {k: sheet["returns"][k] or usual for k, usual in (("horizon_s", 4.0), ("step_s", 0.5))}
    return check_policy.check(policy, sheet, asked, **{
        "cameras": check_policy.cameras_of(sheet, registry.dataset(dataset)), "sample": "/nowhere", **more})


def _failed(out):
    return {f["check"]: f["text"] for f in out["findings"] if f["answer"] == "failed"}


@pytest.fixture
def served(evaluation):
    """The policy behind a server in this process."""
    pytest.importorskip("grpc_tools")
    import policy_client
    import policy_server
    import registry

    running = []

    def start(policy, sheet):
        server, address = policy_server.serve(policy_server.PolicyServer(policy, 4.0, 0.1))
        running.append(server)
        return policy_client.RemotePolicy(policy.name, address, registry.images(registry.policy(sheet)))

    yield start
    for server in running:
        server.stop(0)


@pytest.mark.parametrize("name", RULES)
def test_a_policy_by_rule_passes_here_and_through_the_server(served, name):
    import policies
    import registry

    policy = policies.load(registry.policy(name)["code"])
    remote = served(policy, name)
    here, there = (_check(p, name) for p in (policy, remote))
    expect(remote.plan_s > 0 and remote.start == (0.0, 0.0, 0.0), f"what the server has measured, and where a run goes on: {remote.plan_s} {remote.start}")
    for out in (here, there):
        expect({f["answer"] for f in out["findings"]} == {"passed", "does not apply"}, f"{out['findings']}")
        expect(out["measured"]["plans"] >= 10 and 0 < out["measured"]["plan_s"] <= out["measured"]["longest_plan_s"]
               and out["measured"]["memory"]["ram_gb"] > 0.01, f"{out['measured']}")
    expect([(f["check"], f["answer"]) for f in here["findings"]] == [(f["check"], f["answer"]) for f in there["findings"]], "the server changes nothing")


def test_the_recorded_drive_is_not_asked(evaluation):
    import policies

    out = _check(policies.ReplayHuman(), "replay_human")
    expect([(f["check"], f["answer"]) for f in out["findings"]] == [("plans", "does not apply")] and out["measured"] == {}, f"{out}")


# ── mistakes ─────────────────────────────────────────────────────────────────────────────


class Misreads:
    """A policy that takes something in the observation for something else."""

    def __init__(self, name, see=lambda obs: obs, say=lambda plan, obs: plan):
        import policies

        self.policy, self.see, self.say = policies.load(name), see, say
        self.name = self.policy.name

    def plan(self, obs):
        return self.say(self.policy.plan(self.see(obs)), obs)


def _now(change):
    """The state at the decision, or what a policy takes for it."""
    return lambda o: replace(o, ego_history=[*o.ego_history[:-1], change(o)])


def _speed(at, factor=1.0):
    def of_that_moment(o):
        e, then = o.ego_state, o.ego_history[at]
        v = factor * math.hypot(then.vx, then.vy)
        return replace(e, vx=v * math.cos(e.yaw), vy=v * math.sin(e.yaw))
    return _now(of_that_moment)


def _turned(angle, x, y):
    c, s = math.cos(angle), math.sin(angle)
    return c * x - s * y, s * x + c * y


def _seen(o, point):
    return _turned(-o.ego_state.yaw, point[0] - o.ego_state.x, point[1] - o.ego_state.y)


def _put(o, point):
    x, y = _turned(o.ego_state.yaw, *point)
    return x + o.ego_state.x, y + o.ego_state.y


def _boxes(change):
    """`change` gives the place of a box in the world anew: (observation, box) -> (x, y)"""
    return lambda o: replace(o, agent_history={
        k: [replace(b, **dict(zip("xy", change(o, b)))) for b in track] for k, track in o.agent_history.items()})


def _in_view(change):
    return _boxes(lambda o, b: _put(o, change(*_seen(o, (b.x, b.y)))))


def _route(change):
    return lambda o: replace(o, route=[change(o, p) for p in o.route])


def _mirrored(o, p):
    ahead, left = _seen(o, p)
    return _put(o, (ahead, -left))


def _numbers(size):
    return lambda plan, o: [(x, y + random.gauss(0.0, size)) for x, y in plan]


def _by(size, key):
    """The end of the plan depends on something that has no meaning."""
    return lambda plan, o: [(x, y + size * random.Random(str(key(o))).random()) for x, y in plan]


# name: (policy, how it sees what it is given, what it makes of its plan, the question that finds it, words in the answer)
MISTAKES = {
    "speed of two seconds before": ("route_idm", _speed(0), None, "speed", "two seconds before"),
    "speed of a second before": ("route_idm", _speed(10), None, "speed", "a second before"),
    "speed taken for km/h": ("route_idm", _speed(-1, 1 / 3.6), None, "speed", "taken for km/h"),
    "speed given in km/h": ("constant_velocity", _speed(-1, 3.6), None, "speed", "given in km/h"),
    "speed that is always the same, and turns that are not": ("constant_turn_rate", _now(lambda o: replace(
        o.ego_state, vx=8.0 * math.cos(o.ego_state.yaw), vy=8.0 * math.sin(o.ego_state.yaw))), None, "speed", "if it did not reach it"),
    "speed that is always the same": ("route_idm", _now(lambda o: replace(o.ego_state, vx=8.0, vy=0.0)), None, "input motion", "does not reach it"),
    "plan in the axes of the world": ("constant_velocity", None, lambda plan, o: [_turned(o.ego_state.yaw, *p) for p in plan], "axes", "with another direction"),
    "plan in the place of the world": ("route_idm", None, lambda plan, o: [_put(o, p) for p in plan], "axes", "with another place"),
    "boxes in the frame of the vehicle": ("reactive_idm", _boxes(lambda o, b: _seen(o, (b.x, b.y))), None, "axes", "with another place"),
    "boxes with y to the right": ("route_idm", _in_view(lambda x, y: (x, -y)), None, "tracks", "a car across the bend for one"),
    "boxes with x to the rear": ("reactive_idm", _in_view(lambda x, y: (-x, y)), None, "tracks", "a car behind for one"),
    "boxes with x to the right and y ahead": ("reactive_idm", _in_view(lambda x, y: (y, -x)), None, "tracks", "a car to the left for one"),
    "no boxes": ("route_idm", lambda o: replace(o, agent_history={}), None, "input tracks", "does not reach it"),
    "boxes of cars that it takes for nothing": ("route_idm", _boxes(lambda o, b: _put(o, (900.0 - b.x + o.ego_state.x, 0.0))), None, "input tracks", "does not reach it"),
    "left for right in the route": ("route_idm", _route(_mirrored), None, "command", "left and right are swapped"),
    "no route": ("route_idm", lambda o: replace(o, route=[_put(o, (2.0 * k, 0.0)) for k in range(40)]), None, "input route", "does not reach it"),
    "route in the frame of the vehicle": ("route_idm", _route(_seen), None, "axes", "with another place"),
    "numbers of its own": ("constant_velocity", None, _numbers(0.5), "seed", "the same question with the same seed gives"),
    "numbers that its sheet denies": ("constant_velocity", None, _by(3.0, lambda o: o.seed), "seed", "it draws no numbers"),
    "the name of the clip": ("constant_velocity", None, _by(3.0, lambda o: o.clip_id), "axes", "with another clip name"),
    "the time of the day": ("constant_velocity", None, _by(3.0, lambda o: o.t0_us), "axes", "with another clock"),
}


@pytest.mark.parametrize("name", MISTAKES)
def test_a_mistake_in_reading_the_input_is_rejected(evaluation, name):
    """And nothing else fails, because the rest can only be told once this is right."""
    random.seed(1)
    policy, see, say, question, words = MISTAKES[name]
    out = _check(Misreads(policy, see or (lambda o: o), say or (lambda plan, o: plan)), policy)
    failed = _failed(out)
    expect(list(failed) == [question] and words in failed[question], f"{name}: {failed or 'nothing fails'}")


@pytest.mark.parametrize("plan, words", [
    (lambda o: None, "0 of 8 points"), (lambda o: [(1.0, 0.0)] * 3, "3 of 8 points"), (lambda o: [(math.nan, 0.0)] * 8, "no numbers"),
    (lambda o: 5, "no list of points"), (lambda o: 1 / 0, "ZeroDivisionError")], ids=["none", "short", "nan", "number", "error"])
def test_a_policy_without_a_plan_is_asked_nothing_else(evaluation, plan, words):
    import types

    out = _check(types.SimpleNamespace(name="stationary", plan=plan), "stationary")
    expect([f["check"] for f in out["findings"]] == ["plans"] and words in _failed(out)["plans"], f"{out['findings']}")


def test_a_policy_that_uses_what_its_sheet_does_not_name_is_rejected(evaluation):
    import policies

    for policy, sheet, key in ((policies.ReactiveIDM(), "constant_turn_rate", "tracks"), (policies.ConstantVelocity(), "stationary", "motion"),
                               (Misreads("constant_velocity", say=lambda plan, o: [
                                   (x, y + 0.01 * _seen(o, o.route[-1])[1]) for x, y in plan]), "constant_velocity", "route")):
        failed = _failed(_check(policy, sheet))
        expect(list(failed) == ["sheet"] and f"`{key}`" in failed["sheet"], f"{key}: {failed}")


def test_a_policy_that_takes_the_axes_of_the_world_for_its_own_is_found_through_the_server(served):
    """The client asks in the vehicle's own axes, in which this mistake changes nothing, and AlpaSim in others."""
    wrong = MISTAKES["plan in the axes of the world"]
    remote = served(Misreads(wrong[0], say=wrong[2]), wrong[0])
    failed = _failed(_check(remote, wrong[0]))
    expect(list(failed) == ["axes"] and "with another direction" in failed["axes"], f"{failed}")
    expect(remote.start == (0.0, 0.0, 0.0), "the runner goes on with the same client")


def test_a_policy_that_draws_numbers_is_judged_by_its_mean(evaluation):
    """A small change of a number can give it another plan, which says nothing about its axes."""
    import registry

    chaos = _by(30.0, lambda o: (o.seed, o.ego_state.x))
    sheet = {**registry.policy("constant_velocity"), "seeded": True}
    out = _check(Misreads("constant_velocity", say=chaos), sheet)
    axes = next(f for f in out["findings"] if f["check"] == "axes")
    expect(axes["answer"] == "not measured" and "scatter too much" in axes["text"], f"{axes}")
    out = _check(Misreads("constant_velocity", say=_by(0.6, lambda o: (o.seed, o.ego_state.x))), sheet)
    expect(not _failed(out) and next(f for f in out["findings"] if f["check"] == "axes")["answer"] == "passed", f"{out['findings']}")
    turned = _check(Misreads("constant_velocity", say=lambda plan, o: chaos([_turned(o.ego_state.yaw, *p) for p in plan], o)), sheet)
    expect(list(_failed(turned)) == ["axes"], f"{turned['findings']}")
    # One without a seed: nothing can be repeated, so little can be said.
    random.seed(1)
    free = _check(Misreads("constant_velocity", say=_numbers(0.02)), {**sheet, "seeded": False})
    expect({f["check"]: f["answer"] for f in free["findings"] if f["check"] in ("seed", "axes", "input motion", "speed")}
           == {"seed": "does not apply", "axes": "passed", "input motion": "passed", "speed": "passed"}, f"{free['findings']}")
    # It minds no boxes, and its plans differ anyway. That is no proof that they reach it.
    deaf = _check(Misreads("constant_velocity", say=_numbers(0.02)), {**sheet, "seeded": False, "needs": {**sheet["needs"], "tracks": True}})
    tracks = next(f for f in deaf["findings"] if f["check"] == "input tracks")
    expect(tracks["answer"] == "not measured" and "but so it is for the same question" in tracks["text"], f"{tracks}")


def test_the_first_plan_does_not_count_for_the_time(evaluation):
    """It may include what is done only once, such as loading a kernel."""
    import time

    asked = []

    def slow(plan, o):
        time.sleep(0 if asked else 0.4)
        asked.append(o)
        return plan

    measured = _check(Misreads("constant_velocity", say=slow), "constant_velocity")["measured"]
    expect(0 < measured["plan_s"] <= measured["longest_plan_s"] < 0.4 and measured["plans"] == len(asked), f"{measured}")


# ── the wrappers of learned policies ─────────────────────────────────────────────────────


def _cameras(name):
    """What it sees through in a run on NVIDIA's dataset. Only a wrapper that cuts or scales images needs them in full size."""
    import check_policy
    import registry

    def smaller(c, times=6):
        return replace(c, width=c.width // times, height=c.height // times, fx=c.fx / times, fy=c.fy / times,
                       cx=(c.cx + 0.5) / times - 0.5, cy=(c.cy + 0.5) / times - 0.5)

    there = check_policy.cameras_of(registry.policy(name), registry.dataset("nvidia_physicalai_av"))
    return there if name in ("diffusiondrive", "vavam") else {k: (smaller(c), hz) for k, (c, hz) in there.items()}


def test_a_policy_sees_the_scenes_as_in_a_run(evaluation):
    """Through its own cameras if it has any. Of converted images there are as many as of the slowest camera they are made from,
    and of simulated ones ten a second."""
    import check_policy
    import registry

    sheet, data, own = registry.policy("diffusiondrive"), registry.dataset("nvidia"), registry.camera_set("nuplan")
    data["cameras"]["camera_cross_left_120fov"]["hz"] = 12
    there = check_policy.cameras_of(sheet, data, registry.match(sheet, data, "open_loop")["converted"])
    expect(there == {"cam_l0": (own["cam_l0"], 12), "cam_f0": (own["cam_f0"], 30), "cam_r0": (own["cam_r0"], 30)}, f"{there}")
    expect(check_policy.cameras_of(sheet, data) == {name: (own[name], 10) for name in there}, "in a simulator")
    there = check_policy.cameras_of(registry.policy("alpamayo_1_5"), data)
    expect(there["camera_cross_left_120fov"] == (registry.camera_set("nvidia")["camera_cross_left_120fov"], 12), f"{there}")


WRAPPERS = {"diffusiondrive": networks.diffusiondrive, "vavam": networks.vavam, "alpamayo_1_5": networks.alpamayo,
            "alpamayo2_super": networks.alpamayo2}


@pytest.mark.parametrize("name", WRAPPERS)
def test_the_wrapper_of_a_learned_policy_passes(evaluation, monkeypatch, name):
    out = _check(WRAPPERS[name](monkeypatch), name, cameras=_cameras(name))
    # Alpamayo 2 wants seven cameras to be there, and leaves the images of this one out when it drives.
    unused = {"input camera_rear_tele_30fov", "input camera_rear_tele_30fov 0.3 s back"} if name == "alpamayo2_super" else set()
    expect(_failed(out).keys() == unused, f"{_failed(out)}")
    expect({f["check"] for f in out["findings"] if f["answer"] == "not measured"} == {"sample"}, f"{out['findings']}")


def _june_status(policy, obs):
    """The status of June: velocity and acceleration as the dataset has them, in the world frame."""
    e = obs.ego_state
    ax, ay = _turned(e.yaw, e.ax, e.ay)
    return policy._torch.tensor([0.0, 1.0, 0.0, 0.0, e.vx, e.vy, ax, ay], dtype=policy._torch.float32)


def _earlier(policy, obs, right):
    """The images are of the decision, and the status is of the row in the middle of a file."""
    return right(replace(obs, ego_history=obs.ego_history[:1]))


def _from_the_roof(obs):
    """The cloud as the sensor sees it: everything lower than the roof is below zero, where the raster leaves it out."""
    import types

    sensors = obs.sensors
    return replace(obs, sensors=types.SimpleNamespace(frames=sensors.frames, lidar=lambda t_us: sensors.lidar(t_us) - np.array([1.2, 0.0, 1.9], np.float32)))


JUNE = {
    "status in the world's frame": (lambda p, right: {"_status": lambda obs: _june_status(p, obs)}, "axes", "with another direction"),
    "status of another moment": (lambda p, right: {"_status": lambda obs: _earlier(p, obs, right["_status"])}, "speed", "two seconds before"),
    "cloud in the sensor's frame": (lambda p, right: {"_lidar": lambda obs: right["_lidar"](_from_the_roof(obs))}, "input lidar", "does not reach it"),
}


@pytest.mark.parametrize("error", JUNE)
def test_an_error_of_june_in_the_wrapper_of_diffusiondrive_is_rejected(evaluation, monkeypatch, error):
    change, question, words = JUNE[error]
    policy = networks.diffusiondrive(monkeypatch)
    for name, wrong in change(policy, {"_status": policy._status, "_lidar": policy._lidar}).items():
        setattr(policy, name, wrong)
    failed = _failed(_check(policy, "diffusiondrive", cameras=_cameras("diffusiondrive")))
    expect(list(failed) == [question] and words in failed[question], f"{error}: {failed or 'nothing fails'}")


@pytest.mark.parametrize("june", [True, False])
def test_the_commands_of_june_were_left_for_right(evaluation, june):
    """SparseDrive knows the commands [right, left, straight on]. The experiment gave it [1, 0, 0] for a drive that went left."""
    import registry

    class SparseDrive:
        name = "sparsedrive"

        def plan(self, obs):
            lateral = _seen(obs, obs.route[-1])[1]
            command = ([1, 0, 0] if lateral > 3 else [0, 1, 0] if lateral < -3 else [0, 0, 1]) if june else (
                [0, 1, 0] if lateral > 3 else [1, 0, 0] if lateral < -3 else [0, 0, 1])
            return networks._drive(math.hypot(obs.ego_state.vx, obs.ego_state.vy), (-1, 1, 0)[command.index(1)] / 12.0, math.inf, obs.dt_s, obs.n_steps)

    sheet = {**registry.policy("constant_velocity"), "trained_on": ["nuScenes"]}
    failed = _failed(_check(SparseDrive(), {**sheet, "needs": {**sheet["needs"], "route": True}}))
    expect(list(failed) == (["command"] if june else []) and "left and right are swapped" in failed.get("command", "left and right are swapped"), f"{failed}")


def test_images_that_a_wrapper_leaves_out_are_noticed(evaluation, monkeypatch):
    """The policy that saw one image instead of eight still planned."""
    policy = networks.vavam(monkeypatch)
    right = policy.enc
    policy.enc = lambda images: right(np.repeat(images[-1:], len(images), 0))
    failed = _failed(_check(policy, "vavam", cameras=_cameras("vavam")))
    expect(list(failed) == ["input cam_f0 3.5 s back"], f"{failed}")
    policy = networks.alpamayo(monkeypatch)
    images = policy._images
    policy._images = lambda obs: (lambda frames, cameras: (np.concatenate([frames[:8], frames[4:8], frames[12:]]), cameras))(*images(obs))
    failed = _failed(_check(policy, "alpamayo_1_5", cameras=_cameras("alpamayo_1_5")))
    expect(list(failed) == ["input camera_cross_right_120fov", "input camera_cross_right_120fov 0.3 s back"], f"{failed}")


def test_a_camera_that_is_waived_does_not_hide_a_wrong_speed(evaluation, monkeypatch):
    """Alpamayo 2 fails with one of its cameras for good. What else goes wrong has to be seen all the same."""
    import check_inputs
    import registry

    sheet, policy = registry.policy("alpamayo2_super"), networks.alpamayo2(monkeypatch)
    out = _check(policy, "alpamayo2_super", cameras=_cameras("alpamayo2_super"))
    problems, remarks = check_inputs.judged(out, sheet)
    expect(not problems and remarks[0].startswith("'input camera_rear_tele_30fov' fails and is waived: "), f"{problems} {remarks}")
    right = policy._ego_history

    def shorter(o):
        """Its motion in a unit of its own: every way is 3.6 times as short."""
        now = o.ego_state
        return right(replace(o, ego_history=[replace(e, x=now.x + (e.x - now.x) / 3.6, y=now.y + (e.y - now.y) / 3.6) for e in o.ego_history]))

    policy._ego_history = shorter
    problems, _ = check_inputs.judged(_check(policy, "alpamayo2_super", cameras=_cameras("alpamayo2_super")), sheet)
    expect(len(problems) == 1 and problems[0].startswith("speed: ") and "taken for km/h" in problems[0], f"{problems}")


def test_a_network_that_makes_no_sense_of_drawings_is_not_called_wrong(evaluation):
    """It was trained on photographs. But a mistake that explains its plans is one all the same."""
    import registry

    sheet = {**registry.policy("route_idm"), "trained_on": ["photographs"]}

    def lost(step_m):
        """It goes straight on, whatever it sees."""
        def say(plan, o):
            seen = math.hypot(o.ego_state.vx, o.ego_state.vy) + len(o.agent_history) + _seen(o, o.route[-1])[1]
            return [(step_m * k + 1e-3 * seen, 0.0) for k in range(len(plan))]
        return say

    # So slowly that it never gets to the crossing, and over it.
    for step_m, of_a_rule in ((0.3, {"speed", "tracks"}), (2.9, {"speed", "command"})):
        out = _check(Misreads("route_idm", say=lost(step_m)), sheet)
        answers = {f["check"]: f["answer"] for f in out["findings"]}
        expect("failed" not in answers.values() and [answers[k] for k in ("speed", "command", "tracks")] == ["not measured"] * 3, f"{out['findings']}")
        failed = _failed(_check(Misreads("route_idm", say=lost(step_m)), "route_idm"))
        expect(set(failed) == of_a_rule, f"of a rule more can be expected: {failed}")
    for name in ("speed of two seconds before", "left for right in the route", "boxes with y to the right"):
        policy, see, _, question, words = MISTAKES[name]
        failed = _failed(_check(Misreads(policy, see), sheet))
        expect(list(failed) == [question] and words in failed[question], f"{name}: {failed}")


# ── an example of its authors ────────────────────────────────────────────────────────────


def test_examples_of_its_authors_are_kept_and_compared(evaluation, monkeypatch, tmp_path):
    import check_policy
    import registry

    sheet, policy = registry.policy("diffusiondrive"), networks.diffusiondrive(monkeypatch)
    ask = check_policy.Asker(policy, sheet, sheet["returns"], _cameras("diffusiondrive"), "Car")
    observation = ask.observation(check_policy.given(check_policy.FULL), 1, check_policy.HOME)
    plan = policy.plan(observation)

    def sample():
        out = _check(policy, "diffusiondrive", cameras=_cameras("diffusiondrive"), sample=str(tmp_path))
        return next(f for f in out["findings"] if f["check"] == "sample")

    expect(sample()["answer"] == "not measured" and str(tmp_path) in sample()["text"], "there is none yet")
    check_policy.write_sample(str(tmp_path / "one"), sheet, observation, plan, "their demo.py at commit 1234567", within_m=0.01)
    expect(sample()["answer"] == "passed" and "their demo.py at commit 1234567" in sample()["text"], f"{sample()}")
    again, _ = check_policy.read_sample(str(tmp_path / "one"))
    for camera in sheet["needs"]["cameras"]:
        here, there = (o.sensors.frames(camera, [o.t0_us])[0] for o in (observation, again))
        expect(np.array_equal(here, there), f"{camera} is another image")
    expect(np.array_equal(*(o.sensors.lidar(o.t0_us) for o in (observation, again))), "the cloud is another one")
    expect(replace(again, sensors=None) == replace(observation, sensors=None, route=[list(p) for p in observation.route]), "something else has changed")

    right = policy._camera
    policy._camera = lambda obs: right(obs)[::-1] * np.array([[[1.0]], [[2.0]], [[4.0]]], np.float32)       # other colours, another scale
    expect(sample()["answer"] == "failed", f"{sample()}")
    policy._camera = right
    check_policy.write_sample(str(tmp_path / "two"), sheet, observation, [(x + 1.0, y) for x, y in plan], "their other demo", within_m=0.5)
    expect(sample()["answer"] == "failed" and "for 2 example(s)" in sample()["text"] and "a plan 1 m away" in sample()["text"]
           and "their other demo" in sample()["text"], f"{sample()}")
    whole = json.loads((tmp_path / "two" / "sample.json").read_text())
    for broken, why in (({"plan": []}, "KeyError"), ({**whole, "plan": []}, "ValueError: there is no plan in it")):
        (tmp_path / "two" / "sample.json").write_text(json.dumps(broken))
        expect(sample()["answer"] == "failed" and f"two cannot be read: {why}" in sample()["text"], f"{sample()}")
    policy.agent.forward = lambda given: None
    failed = _failed(_check(policy, "diffusiondrive", cameras=_cameras("diffusiondrive"), sample=str(tmp_path)))
    expect(list(failed) == ["plans"], f"{failed}")


def test_an_example_is_made_as_the_guide_says(evaluation, monkeypatch, tmp_path):
    """The code of README.md, with images and a motion where the dots are."""
    import check_policy
    from scenario import EgoState

    code, = re.findall(r"```python\nimport registry\n(.*?)```", (LAKEHOUSE / "evaluation" / "README.md").read_text(encoding="utf-8"), re.S)
    code = "import registry\n" + code.replace("[(t_us, image), ...]", "seen").replace("[EgoState(t_us, x, y, yaw, vx, vy), ...]", "driven")
    expect("..." not in re.sub("#.*", "", code), f"something else is left open: {code}")
    t0_us, policy = 5_000_000, networks.vavam(monkeypatch)
    known = {"t0_us": t0_us, "seen": [(t0_us - 500_000 * k, np.full((1080, 1920, 3), 30 * k, np.uint8)) for k in range(8)],
             "driven": [EgoState(t0_us - 100_000 * k, -0.5 * k, 0.0, 0.0, 5.0, 0.0) for k in range(20, -1, -1)]}
    monkeypatch.setattr(check_policy, "SAMPLES", str(tmp_path))
    exec(code, {**known, "plan": [(0.0, 0.0)] * 6})
    observation, _ = check_policy.read_sample(str(tmp_path / "vavam" / "demo"))
    for plan, answer in ((policy.plan(observation), "passed"), ([(x, y + 0.2) for x, y in policy.plan(observation)], "failed")):
        exec(code, {**known, "plan": plan})
        out = _check(policy, "vavam", cameras=_cameras("vavam"), sample=None)
        said = next(f for f in out["findings"] if f["check"] == "sample")
        expect(said["answer"] == answer and "their demo, at commit 1234567" in said["text"], f"{said}")


# ── the scenes themselves ────────────────────────────────────────────────────────────────


def test_the_scenes_pass_the_check_of_a_dataset(evaluation):
    """The two checks were written apart from each other. Motion, boxes, images and clouds of a scene have to agree."""
    import check_dataset
    import check_policy
    import registry
    from scenario import ClipInfo, Scenario

    sheet = {**registry.policy("route_idm"), "needs": {**registry.policy("route_idm")["needs"], "lidar": True, "cameras": {"camera_front": {}}}}
    dataset = {**registry.dataset("synthetic"), "lidar": True, "road_edges": False, "route": False}
    cameras = {name: (camera, 10) for name, camera in registry.camera_set("synthetic").items()}
    ask = check_policy.Asker(None, sheet, {"horizon_s": 4.0, "step_s": 0.5}, cameras, "automobile")
    cars = (check_policy.CAR_AHEAD, (24.0, 3.5, 0.0), (14.0, -4.5, 0.0), (32.0, 3.5, -7.0))
    worlds = {f"{speed}-{change}-{bend}": check_policy.World(speed, change, bend, cars)
              for speed, change, bend in ((8.0, 0.0, 0.0), (7.0, -1.0, 0.02), (9.0, 2.0, -0.03), (12.0, -3.0, 0.01), (6.0, 1.5, 0.05), (10.0, -2.5, -0.02))}

    class Reader(check_policy.Shown):
        def __init__(self, whole, now_us):
            self.whole, self.now_us = whole, now_us

        def __getattr__(self, name):
            return getattr(self.whole, name)

        def frame_times(self, camera, t_us):
            if max(t_us) > self.now_us:
                raise ValueError("this has not happened yet")
            return self.whole.frame_times(camera, t_us)

        def frames(self, camera, t_us):
            self.frame_times(camera, t_us)
            return self.whole.frames(camera, t_us)

        def lidar(self, t_us):
            if t_us > self.now_us:
                raise ValueError("this has not happened yet")
            return self.whole.lidar(t_us)

    class Scenes:
        name = "synthetic"

        def list_clips(self):
            return list(worlds)

        def clip_info(self, clip_id):
            return ClipInfo(drive_id=clip_id)

        def load(self, clip_id):
            o = ask.observation(check_policy.given(worlds[clip_id]), 1, check_policy.Place(x=40.0, y=-90.0, yaw=0.7))
            return Scenario(clip_id, self.name, o.ego_history, o.agent_history, o.ego_length, o.ego_width, ego_center=o.ego_center,
                            cameras=o.cameras)

        def sensor_reader(self, clip_id, max_t_us):
            o = ask.observation(check_policy.given(worlds[clip_id]), 1, check_policy.Place(x=40.0, y=-90.0, yaw=0.7))
            return Reader(o.sensors, max_t_us)

    out = check_dataset.check(Scenes(), dataset)
    passed = {f["check"] for f in out["findings"] if f["answer"] == "passed"}
    expect(not _failed(out) and passed >= {"attitude", "speed", "moment", "acceleration", "standing", "moving", "own box", "ground",
                                           "boxes seen by camera_front"}, f"{out['findings']}")
