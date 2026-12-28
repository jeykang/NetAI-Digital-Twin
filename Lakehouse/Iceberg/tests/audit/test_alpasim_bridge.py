"""The policy bridge: this project's policies inside AlpaSim (evaluation/alpasim/plugin)."""
import importlib.util
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import types

import pytest

from .contracts import LAKEHOUSE, expect

PLUGIN = "evaluation/alpasim/plugin/alpasim_harness/harness_model.py"
CAMERA = "camera_front_wide_120fov"


def fields(**values):
    return types.SimpleNamespace(**values)


@pytest.fixture
def bridge(tmp_path, monkeypatch, evaluation):
    """The plugin, with stand-ins for what it imports from AlpaSim 0.134.0 and for torch."""
    np = pytest.importorskip("numpy")

    class Tensor:
        """An image that the driver decoded on the GPU."""

        def __init__(self, array):
            self.array = array

        def detach(self):
            return self

        def cpu(self):
            return self

        def numpy(self):
            return self.array

    class ModelPrediction:
        def __init__(self, candidate_positions, candidate_rotations, selected_index=0):
            self.positions = candidate_positions[selected_index]
            self.rotations = candidate_rotations[selected_index]

        @classmethod
        def from_planar(cls, trajectory_xy, headings):
            cos, sin, zero, one = np.cos(headings), np.sin(headings), 0 * headings, 1 + 0 * headings
            rotations = np.stack([cos, -sin, zero, sin, cos, zero, zero, zero, one], -1).reshape(-1, 3, 3)
            return cls(np.column_stack([trajectory_xy, zero])[None], rotations[None])

    for name, contents in (
        ("torch", {"Tensor": Tensor, "device": str}),
        ("alpasim_driver", {}),
        ("alpasim_driver.models", {}),
        ("alpasim_driver.models.base", {"BaseTrajectoryModel": object, "DriveCommand": int,
                                        "ModelPrediction": ModelPrediction, "PredictionInput": object}),
        ("alpasim_driver.schema", {"ModelConfig": object}),
    ):
        module = types.ModuleType(name)
        vars(module).update(contents)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("HARNESS_DIR", str(LAKEHOUSE / "evaluation"))
    spec = importlib.util.spec_from_file_location("harness_model_under_test", LAKEHOUSE / PLUGIN)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    monkeypatch.setattr(plugin, "DRIVER_DIR", str(tmp_path / "run/driver"), raising=False)
    plugin.Tensor = Tensor
    return plugin


def pose(t_us, x, y, yaw, z=0.0, roll=0.0, pitch=0.0):
    """One entry of ego_pose_history: a PoseAtTime message."""
    (cr, sr), (cp, sp), (cy, sy) = ((math.cos(a / 2), math.sin(a / 2)) for a in (roll, pitch, yaw))
    return fields(timestamp_us=t_us, pose=fields(
        vec=fields(x=x, y=y, z=z),
        quat=fields(w=cr * cp * cy + sr * sp * sy, x=sr * cp * cy - cr * sp * sy,
                    y=cr * sp * cy + sr * cp * sy, z=cr * cp * sy - sr * sp * cy)))


def drive(bridge, history, speed=10.0, acceleration=0.0, images=None, policy="constant_velocity", plan=None):
    """What the driver does at one decision: (the policy's observation, the prediction)."""
    model = bridge.HarnessPolicyModel(policy, "cuda", [CAMERA], 8, 2)
    seen, wrapped = [], model._policy

    def watch(obs):
        seen.append(obs)
        return wrapped.plan(obs) if plan is None else plan(obs)

    model._policy = fields(plan=watch)
    prediction = model.predict(fields(
        camera_images=images or {CAMERA: []}, command=1, speed=speed, acceleration=acceleration,
        ego_pose_history=history, inference_seed=0, previous_plan=None, route=None))
    return seen[0], prediction


# 10 m/s towards (0.8, 0.6), slightly uphill and leaning.
YAW = math.atan2(0.6, 0.8)
STRAIGHT = [pose(k * 100_000, 100 + 0.8 * k, 50 + 0.6 * k, YAW, 2 + 0.01 * k, 0.02, -0.01)
            for k in range(11)]


def test_policy_sees_the_poses_alpasim_sends(bridge):
    obs, _ = drive(bridge, STRAIGHT, acceleration=0.5)
    now, sent = obs.ego_state, STRAIGHT[-1]
    expect(obs.t0_us == 1_000_000 and len(obs.ego_history) == 11, f"history up to {obs.t0_us}")
    expect((now.x, now.y, now.z) == pytest.approx((108, 56, 2.1)), f"position {now.x, now.y, now.z}")
    expect(now.yaw == pytest.approx(YAW, abs=1e-3), f"yaw {now.yaw}, sent {YAW}")
    q = sent.pose.quat
    expect((now.qx, now.qy, now.qz, now.qw) == pytest.approx((q.x, q.y, q.z, q.w)),
           f"rotation {now.qx, now.qy, now.qz, now.qw}, sent {vars(q)}")
    speeds = [(e.vx, e.vy) for e in obs.ego_history]
    expect(all(v == pytest.approx((8, 6), abs=0.02) for v in speeds), f"speeds in the world frame {speeds}")
    expect((now.ax, now.ay) == (0.5, 0.0), f"acceleration {now.ax, now.ay}")


def test_nuplans_front_camera_has_its_own_name(bridge):
    """AlpaSim's configuration for VaVAM gives the vehicle that camera, but calls it by NVIDIA's name. The policy asks for
    the camera that it was trained with (registry/cameras/nuplan.yaml)."""
    np = pytest.importorskip("numpy")
    image = np.full((4, 6, 3), 90, np.uint8)
    obs, _ = drive(bridge, STRAIGHT, images={CAMERA: [(900_000, image)]})
    expect(set(obs.sensors.available()) == {"cam_f0", CAMERA}, f"{obs.sensors.available()}")
    for name in ("cam_f0", CAMERA):
        expect(obs.sensors.frame_times(name, [1_000_000]) == [900_000] and (obs.sensors.frames(name, [1_000_000])[0] == image).all(), f"{name}")
    obs, _ = drive(bridge, STRAIGHT, images={"camera_cross_left_120fov": [(900_000, image)]})
    with pytest.raises(LookupError, match="cam_f0 is not among the cameras AlpaSim delivers"):
        obs.sensors.frames("cam_f0", [1_000_000])


def test_speed_comes_from_the_poses_where_alpasim_reports_none(bridge):
    obs, prediction = drive(bridge, STRAIGHT, speed=0.0)         # as while it replays the recorded drive
    speed = math.hypot(obs.ego_state.vx, obs.ego_state.vy)
    expect(speed == pytest.approx(10, abs=0.01), f"the policy is told {speed} m/s")
    expect(prediction.positions[-1][0] == pytest.approx(40, abs=0.05),
           f"at constant velocity the car is {prediction.positions[-1][0]} m ahead after 4 s")


def headings(prediction):
    return [math.atan2(r[1][0], r[0][0]) for r in prediction.rotations]


def test_plan_goes_back_with_its_own_headings(bridge):
    turn = 0.2                                      # rad/s, on a circle with a radius of 50 m
    circle = [pose(k * 100_000, 50 * math.sin(turn * k / 10), 50 - 50 * math.cos(turn * k / 10), turn * k / 10)
              for k in range(11)]
    _, prediction = drive(bridge, circle, policy="constant_turn_rate")
    expect([len(prediction.positions), len(prediction.rotations)] == [8, 8], "8 waypoints for 4 s at 2 Hz")
    expected = [turn * (k + 1) / 2 for k in range(8)]
    expect(headings(prediction) == pytest.approx(expected, abs=0.06),
           f"headings {headings(prediction)}, on the circle {expected}")

    corner = [(5.0, 0.0), (10.0, 0.0), (14.0, 2.0), (16.0, 6.0)] + [(16.0, 6.0)] * 4        # turns left and stops
    _, prediction = drive(bridge, STRAIGHT, plan=lambda obs: corner)
    expect(prediction.positions[:, :2].tolist() == [list(p) for p in corner], "the waypoints were changed")
    last = headings(prediction)[3:]
    expect(last[0] > 1.0 and len(set(last)) == 1, f"the car turns while it stands: {last}")


def test_images_keep_the_time_they_were_taken(bridge):
    np = pytest.importorskip("numpy")
    # Every 0.5 s, finished 33 ms before the decision; the last one only after it.
    frames = [(t - 33_000, np.full((4, 6, 3), k, np.uint8)) for k, t in enumerate(range(0, 1_500_001, 500_000))]
    frames[1] = (frames[1][0], bridge.Tensor(frames[1][1]))
    asked = [0, 500_000, 900_000, 1_000_000]
    got = {}

    def plan(obs):
        got["times"] = obs.sensors.frame_times(CAMERA, asked)
        got["images"] = obs.sensors.frames(CAMERA, asked)
        got["too early"] = obs.sensors.frames(CAMERA, [-40_000, 0])
        return [(0.0, 0.0)] * obs.n_steps

    drive(bridge, STRAIGHT, images={CAMERA: frames}, plan=plan)
    expect(got["times"] == [-33_000, 467_000, 467_000, 967_000], f"times {got['times']}")
    expect([(int(i[0, 0, 0]), i.shape, i.dtype) for i in got["images"]] ==
           [(k, (4, 6, 3), np.uint8) for k in (0, 1, 1, 2)], f"images {[i[0, 0, 0] for i in got['images']]}")
    expect(got["too early"] == [], "an image from before the first one")


def ask_for(camera):
    return lambda obs: obs.sensors.frames(camera, [obs.t0_us]) and None


@pytest.mark.parametrize("case, error, says", [
    ("poses with position and rotation", TypeError, "pose.vec"),
    ("a pose without a rotation", ValueError, "not usable"),
    ("a camera that is not delivered", LookupError, "camera_cross_left_120fov"),
    ("frames that are not pairs", TypeError, "timestamp_us, image"),
    ("an image of floats", TypeError, "uint8"),
    ("a plan that is too short", ValueError, "3 of 8 points"),
    ("a plan with a hole", ValueError, "not finite"),
])
def test_input_it_cannot_read_stops_the_rollout(bridge, case, error, says):
    np = pytest.importorskip("numpy")
    image = np.zeros((4, 6, 3), np.uint8)
    unset = pose(1_000_000, 0, 0, 0)
    unset.pose.quat = fields(w=0.0, x=0.0, y=0.0, z=0.0)
    arguments = {
        "poses with position and rotation": {"history": [fields(
            timestamp_us=1_000_000, position=(1.0, 2.0, 0.0), rotation=np.eye(3))]},
        "a pose without a rotation": {"history": [unset]},
        "a camera that is not delivered": {"plan": ask_for("camera_cross_left_120fov"),
                                           "images": {CAMERA: [(900_000, image)]}},
        "frames that are not pairs": {"plan": ask_for(CAMERA), "images": {
            CAMERA: [fields(timestamp_us=900_000, image=image)]}},
        "an image of floats": {"plan": ask_for(CAMERA), "images": {CAMERA: [(900_000, image / 255.0)]}},
        "a plan that is too short": {"plan": lambda obs: [(1.0, 0.0)] * 3},
        "a plan with a hole": {"plan": lambda obs: [(1.0, 0.0)] * 7 + [(float("nan"), 0.0)]},
    }[case]
    try:
        drive(bridge, **{"history": STRAIGHT, **arguments})
    except Exception as e:
        # A policy takes a ValueError of the images for a decision without enough history.
        expect(type(e) is error and says in str(e), f"{case}: {type(e).__name__}: {e}")
    else:
        expect(False, f"{case}: the rollout went on")


def test_bridge_names_its_version_in_the_log_and_the_run(bridge, tmp_path, caplog):
    pytest.importorskip("pandas")
    import rollouts

    folder = tmp_path / "run"
    (folder / "driver").mkdir(parents=True)
    (folder / "wizard-config.yaml").write_text("local_usdz_dir: null\n")
    with caplog.at_level(logging.INFO):
        bridge.HarnessPolicyModel("constant_velocity", "cuda", [CAMERA], 8, 2)
    line = f"policy bridge version {rollouts.BRIDGE_VERSION}"
    expect(line in caplog.text and "constant_velocity" in caplog.text, f"the driver's log says {caplog.text!r}")
    expect(rollouts._bridge(str(folder)) == "fixed", "rollouts.py does not recognize the run")
    # A log folder that cannot be written costs the file, not the rollout.
    shutil.rmtree(folder / "driver")
    (folder / "driver/policy-bridge.log").mkdir(parents=True)
    bridge.HarnessPolicyModel("constant_velocity", "cuda", [CAMERA], 8, 2)


def test_rollout_table_asks_for_the_version_the_bridge_writes():
    found = {path: re.findall(r"^BRIDGE_VERSION = (\d+)", (LAKEHOUSE / path).read_text(), re.M)
             for path in (PLUGIN, "evaluation/rollouts.py")}
    expect(len(found[PLUGIN]) == 1 and len({tuple(v) for v in found.values()}) == 1, f"versions {found}")


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_setup_stages_the_current_policies(tmp_path):
    """The driver's container sees copies of evaluation/*.py. With older ones the bridge fails
    in the middle of a run, so the setup must replace them, or end with an error."""
    alpasim, tools = tmp_path / "evaluation/alpasim", tmp_path / "tools"
    staged = alpasim / "repo/data/drivers/harness"
    for folder in (staged, alpasim / "repo/.venv", tools):
        folder.mkdir(parents=True)
    shutil.copy(LAKEHOUSE / "evaluation/alpasim/setup_local.sh", alpasim)
    (tmp_path / "evaluation/metrics.py").write_text("current = True\n")
    (staged / "metrics.py").write_text("current = False\n")            # the newer file of the two
    os.utime(tmp_path / "evaluation/metrics.py", (1, 1))
    for name in ("uv", "cargo"):
        (tools / name).write_text("#!/usr/bin/env bash\necho 'Models: harness'\n")
        (tools / name).chmod(0o755)

    def setup():
        return subprocess.run(["bash", str(alpasim / "setup_local.sh")], capture_output=True, text=True,
                              env={**os.environ, "HOME": str(tmp_path), "PATH": f"{tools}:{os.environ['PATH']}"})

    done = setup()
    expect(done.returncode == 0 and (staged / "metrics.py").read_text() == "current = True\n",
           f"exit {done.returncode}, staged {(staged / 'metrics.py').read_text()!r}: {done.stderr}")
    (staged / "metrics.py").unlink()
    (staged / "metrics.py").mkdir()                                     # cannot be overwritten
    done = setup()
    expect(done.returncode != 0 and "metrics.py" in done.stderr, f"exit {done.returncode}: {done.stderr}")


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("says, status, clips", [
    ("driver-0 | policy bridge version {v}, wrapping constant_velocity", 0, 2),
    ("driver-0 | bridge: AlpaSim reported zero speed; 9.00 m/s from the pose history", 4, 1),
    ("driver-0 | policy bridge version {v}0, wrapping constant_velocity", 4, 1),
], ids=["current", "older", "another number"])
def test_rerun_goes_on_only_with_the_current_bridge(tmp_path, says, status, clips):
    root = tmp_path / "evaluation"
    root.mkdir()
    for name in ("rerun_after_fixes.sh", "rollouts.py"):
        shutil.copy(LAKEHOUSE / "evaluation" / name, root / name)
    version = re.findall(r"^BRIDGE_VERSION = (\d+)", (root / "rollouts.py").read_text(), re.M)
    says = says.format(v=(version or ["3"])[0])
    writes_output = 'while [ $# -gt 0 ]; do if [ "$1" = -o ]; then echo x > "$2"; fi; shift; done'
    for path, body in (("bin/nvidia-smi", "printf '0000:01, 9000\\n0000:02, 10\\n'"),
                       ("hugsim/rerun_warmup.sh", ":"),
                       ("alpasim/run_scene.sh",
                        f'mkdir -p "$RUN_DIR/driver"; echo "{says}" | tee "$RUN_DIR/driver/driver.log"'),
                       ("alpasim/repo/.venv/bin/python", writes_output),
                       (".skip_venv/bin/python", "echo rollouts")):
        program = root / path
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text(f"#!/usr/bin/env bash\n{body}\n")
        program.chmod(0o755)
    for clip in ("bb4394e7", "a07e81de"):
        scene = root / f"alpasim/local_scenes_{clip}_nvidia"
        scene.mkdir(parents=True)
        (scene / "scene.usdz").write_bytes(b"x")
    # A finished run of an older bridge, which must not pass for the one that is wanted.
    old = root / "alpasim/runs/bb4394e7_nvidia_cv2"
    old.mkdir(parents=True)
    (old / "per_clip.parquet").write_bytes(b"x")
    result = subprocess.run(["bash", str(root / "rerun_after_fixes.sh")], capture_output=True, text=True,
                            timeout=60, env={**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}"})
    done = sorted(p.parent.name for p in root.glob("alpasim/runs/*/per_clip.parquet") if p.parent != old)
    expect(result.returncode == status and len(done) == clips, f"exit {result.returncode}, runs {done}: {result.stdout}")
    expect(status == 0 or "older plugin" in result.stdout, f"no word on what to do: {result.stdout}")
