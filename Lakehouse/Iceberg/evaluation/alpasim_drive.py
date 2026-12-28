#!/usr/bin/env python3
"""The half of closed_loop.py that runs in AlpaSim's own Python: it has AlpaSim drive.

    <AlpaSim's python> alpasim_drive.py job.json
    <AlpaSim's python> alpasim_drive.py --version
    <AlpaSim's python> alpasim_drive.py --controller ...    # started by the first of these

closed_loop.py writes the job, starts this program and reads its standard output: a line of JSON when
AlpaSim is ready, then one for every drive as soon as it is over. What AlpaSim prints goes to the
standard error. A drive ends as <folder>/drives/<name>.npz: the path of the vehicle and the boxes it
drove among, read from AlpaSim's log, in the frame and on the clock of the scene.

Written for AlpaSim 0.224.0 (alpasim_scene.ALPASIM_COMMIT). This program uses its engine as a
library, because AlpaSim's own command only reports when every drive is over.
"""
from __future__ import annotations

import asyncio
import ctypes
import glob
import importlib.metadata
import json
import logging
import math
import multiprocessing
import os
import runpy
import signal
import socket
import subprocess
import sys
import traceback
from typing import Optional

import numpy as np

STEP_US = 100_000               # AlpaSim's own interval between two plans
SHUTTER_US = 10_000
# What AlpaSim's own command chooses (src/wizard/configs/controller/default.yaml). Its controller, started without a
# choice, takes the linear one, whose vehicle never drives off again after some of the stops that it makes: its
# acceleration ends a hair below zero there (-1e-12), and it concludes that accelerating has no effect.
CONTROLLER_CONFIG = {"mpc_implementation": "nonlinear"}
# The solver of this controller gives up after 30 iterations, and the vehicle goes on with the control that it has. That is
# enough for every plan that a vehicle can follow (at most 22), but wild ones take up to 60.
ITERATIONS = 300
# How hard the vehicle brakes at most, in m/s2 (see as_late_as_possible). AlpaSim's could do 9.
BRAKES = 8.0
# If it finds no control in more steps than this, the vehicle has not done what the policy planned, and the drive says
# nothing about the policy.
WITHOUT_CONTROL = 5


def configuration(job: dict, controllers: list) -> dict:
    """The three files that AlpaSim wants to read, by name."""
    addresses = {"driver": [job["policy"]], "controller": controllers, "physics": [], "trafficsim": [],
                 "renderer": [job["renderer"]] if job["renderer"] else []}
    at_once = {name: job["parallel"] for name in addresses} | {"controller": 1}
    user = {
        "nr_workers": job["processes"], "eval_processes": max(1, job["scorers"]), "enable_autoresume": False, "extra_cameras": [],
        # The boxes as they are in the dataset. Smoothing them would move a braking car by decimetres.
        "smooth_trajectories": False,
        "prometheus": {"url": None, "worker_ports": [0] * job["processes"]},
        "data_source_provider": {"kind": "usdz", "usdz": {"data_dir": job["scenes"]}},
        "renderer": {"kind": "sensorsim", "video_model_config": None},
        "endpoints": {"do_shutdown": False, "startup_timeout_s": 300, **{
            name: {"skip": not where, "n_concurrent_rollouts": at_once[name]} for name, where in addresses.items()}},
        "simulation_config": {
            "n_sim_steps": job["warmup_steps"] + job["steps"], "n_rollouts": 1, "control_timestep_us": STEP_US,
            # Until the takeover, AlpaSim moves the vehicle along the recorded path. The policy gets to see
            # that, and is asked for its first plan at the takeover.
            "force_gt_duration_us": job["warmup_steps"] * STEP_US, "skip_driver_during_force_gt": True,
            "cameras": [{**camera, "frame_interval_us": STEP_US, "shutter_duration_us": SHUTTER_US}
                        for camera in job["cameras"]],
            "vehicle": None, "physics_update_mode": "NONE", "image_format": job["image_format"],
            "ego_mask_rig_config_id": None, "planner_delay_us": 0, "assert_zero_decision_delay": False,
            "route_generator_type": "RECORDED", "send_vectorized_observation": True,
            "send_recording_ground_truth": job["send_recording"], "min_traffic_duration_us": 0, "write_asl": True},
        # Every scene once, however many drives begin there.
        "scenes": [{"source": {"clip_id": clip_id, "usdz_uuid": scene_uuid}, "policy_start_us": start} for
                   clip_id, scene_uuid, start in sorted({(c["clip_id"], c["scene_uuid"], c["policy_start_us"])
                                                         for c in job["cases"]})]}
    camera = job["cameras"][0]["logical_id"] if job["cameras"] else "none"
    scoring = {
        "enabled": job["scorers"] > 0, "num_processes": max(1, job["scorers"]),
        # AlpaSim would otherwise unpickle what a policy says about its plan, and so run code of the policy's.
        "parse_unstructured_debug_info": False,
        "scene_score": {"enabled": False},                          # needs a map
        "aggregation_modifiers": {"max_dist_to_gt_trajectory": 4.0},
        "vehicle": {"vehicle_corner_roundness": 0.5, "vehicle_shrink_factor": 0.02},
        "vec_map": {"incl_road_edges": True, "incl_traffic_signs": True, "incl_wait_lines": True,
                    "max_num_lanes": 20, "num_pts_per_lane": 20},
        "scorers": {"min_ade": {"time_deltas": [0.5, 1.0, 2.5], "incl_z": False, "target": "GT"},
                    "plan_deviation": {"incl_z": False, "avg_decay_rate": 0.1, "min_timesteps": 5},
                    "image": {"camera_logical_id": camera}, "open_loop_collision": {"horizon_s": 3.0}},
        "video": {"render_video": False, "video_layouts": ["DEFAULT"], "camera_id_to_render": camera,
                  "reasoning_text_refresh_interval_s": 1.0, "render_every_nth_frame": 1,
                  "generate_combined_video": False, "combined_video_speed_factor": 1.0,
                  "map_video": {"map_radius_m": 20, "ego_loc": "BOTTOM_CENTER", "rotate_map_to_ego": True}}}
    network = {name: {"endpoints": [{"address": a, "managed": False} for a in where]}
               for name, where in addresses.items()}
    return {"user": user, "network": network, "eval": scoring}


def _said(debug: bytes) -> dict:
    """What our own policy server says about a plan. Another server may say anything."""
    try:
        said = json.loads(debug or b"{}")
    except ValueError:
        return {}
    return said if isinstance(said, dict) else {}


async def logged(path: str) -> tuple:
    """(what goes into <name>.npz, what the policy said if it ended the drive, plans asked for, seconds
    they took, how often the controller found no control that follows them)."""
    from alpasim_utils.logs import async_read_pb_log

    times, ego, sizes, boxes = [], [], {}, {}
    ahead, said, plans, spent, stopped, lost = (0.0, 0.0), {}, 0, 0.0, False, 0
    async for entry in async_read_pb_log(path):
        kind = entry.WhichOneof("log_entry")
        if kind == "rollout_metadata":
            middle = entry.rollout_metadata.transform_ego_coords_rig_to_aabb.vec
            ahead = middle.x, middle.y
            sizes = {a.actor_id: (a.aabb.size_x, a.aabb.size_y, a.actor_label)
                     for a in entry.rollout_metadata.actor_definitions.actor_aabb}
        elif kind == "actor_poses":
            for a in entry.actor_poses.actor_poses:
                q, v = a.actor_pose.quat, a.actor_pose.vec
                yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z))
                if a.actor_id == "EGO":             # the middle of its box: back to where the poses are
                    c, s = math.cos(yaw), math.sin(yaw)
                    ego.append((v.x - c * ahead[0] + s * ahead[1], v.y - s * ahead[0] - c * ahead[1], yaw))
                else:
                    boxes.setdefault(a.actor_id, []).append((len(times), v.x, v.y, yaw))
            times.append(entry.actor_poses.timestamp_us)
        elif kind == "driver_return":
            plans, stopped = plans + 1, entry.driver_return.terminate_session
            said = _said(entry.driver_return.debug_info.unstructured_debug_info)
            took = said.get("plan_s")
            spent += took if isinstance(took, (int, float)) else 0.0
        elif kind == "controller_return" and plans:     # before the first plan, the vehicle is set to the recorded path
            lost += entry.controller_return.solver_stats.failed_solve_count
    names = sorted(boxes)
    others = np.full((len(names), len(times), 3), np.nan)
    for i, name in enumerate(names):
        for k, *place in boxes[name]:
            others[i, k] = place
    return {"t_us": np.array(times, np.int64), "ego": np.array(ego).reshape(-1, 3), "actors": others,
            "names": np.array(names, str), "labels": np.array([sizes[n][2] for n in names], str),
            "sizes": np.array([sizes[n][:2] for n in names], float).reshape(-1, 2)
            }, said if stopped else None, plans, spent, lost


def _told(version) -> str:
    return " ".join(part for part in (version.version_id, version.git_hash[:12]) if part)


def simulator_version() -> str:
    """The version of the runtime, and the commit that it was installed from if that can be found out."""
    package = importlib.metadata.distribution("alpasim_runtime")
    origin, commit = json.loads(package.read_text("direct_url.json") or "{}"), None
    if "vcs_info" in origin:
        commit = origin["vcs_info"].get("commit_id")
    elif origin.get("url", "").startswith("file://"):
        commit = subprocess.run(["git", "-C", origin["url"][7:], "rev-parse", "HEAD"], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True).stdout.strip()
    return f"alpasim_runtime {package.version}" + (f" ({commit[:12]})" if commit else "")


async def unless_stopped(work, processes: list):
    """Await `work`, but not when one of the processes that it needs has ended: AlpaSim would wait."""
    task = asyncio.ensure_future(work)
    while not (await asyncio.wait([task], timeout=0.2))[0]:
        gone = [p.args[4] for p in processes if p.poll() is not None]
        if gone:
            task.cancel()
            raise RuntimeError(f"AlpaSim's controller has stopped ({gone[0]}), see the lines above")
    return task.result()


async def drive(job: dict, say):
    import yaml
    from alpasim_grpc.v0 import runtime_pb2
    from alpasim_runtime.daemon.engine import DaemonEngine
    from alpasim_utils.types import ClipDataSource, Scene, scene_to_proto

    folder, controllers, processes = job["folder"], [], []
    os.makedirs(os.path.join(folder, "drives"), exist_ok=True)
    os.makedirs(os.path.join(folder, "controller"), exist_ok=True)
    chosen = os.path.join(folder, "alpasim-controller.yaml")
    with open(chosen, "w") as fh:
        yaml.safe_dump(CONTROLLER_CONFIG, fh)
    for _ in range(job["parallel"]):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        processes.append(subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--controller", "--host=127.0.0.1", f"--port={port}",
             "--log-level=WARNING", f"--log_dir={folder}/controller", f"--config={chosen}"], stdout=2, stderr=2,
            env={**os.environ, "OMP_NUM_THREADS": "1"}))
        controllers.append(f"127.0.0.1:{port}")
    paths = {}
    for name, content in configuration(job, controllers).items():
        paths[name] = os.path.join(folder, f"alpasim-{name}.yaml")
        with open(paths[name], "w") as fh:
            yaml.safe_dump(content, fh, sort_keys=False)
    with open(os.path.join(folder, "run_metadata.yaml"), "w") as fh:
        yaml.safe_dump({"run_uuid": job["run"], "run_name": job["run"]}, fh)
    engine = DaemonEngine(user_config=paths["user"], network_config=paths["network"],
                          eval_config=paths["eval"], log_dir=folder)
    await unless_stopped(engine.startup(), processes)
    versions = engine.version_ids
    say({"ready": True, "simulator_version": simulator_version(),
         "renderer_version": _told(versions.sensorsim_version) if job["renderer"] else None,
         "policy_version": _told(versions.egodriver_version)})

    async def one(case: dict):
        scene = Scene(source=ClipDataSource(clip_id=case["clip_id"], usdz_uuid=case["scene_uuid"]),
                      policy_start_us=case["policy_start_us"])
        back = await engine.simulate(runtime_pb2.SimulationRequest(rollout_specs=[runtime_pb2.RolloutSpec(
            nr_rollouts=1, random_seed=case["seed"], scene=scene_to_proto(scene))]))
        result = back.rollout_returns[0]
        told = {"case": case["case"], "error": None if result.success else (result.error or "no reason given")}
        if result.success:
            log, = glob.glob(os.path.join(folder, "rollouts", "*", result.rollout_uuid, "rollout.asl"))
            content, stopped, plans, spent, lost = await logged(log)
            np.savez_compressed(os.path.join(folder, "drives", f"{case['name']}.npz"), **content)
            told |= {"log": os.path.relpath(log, folder), "stopped": stopped, "plans": plans, "plan_s": spent,
                     "metrics": {k: v for k, v in result.aggregated_metrics.items() if math.isfinite(v)}}
            if lost > WITHOUT_CONTROL:
                told["error"] = f"the controller found no control in {lost} steps, so the vehicle did not follow the plans"
        say(told)

    await unless_stopped(asyncio.gather(*map(one, job["cases"])), processes)


def as_late_as_possible(plan: np.ndarray, speed: float) -> Optional[np.ndarray]:
    """A plan that no vehicle could follow, because it would have to brake harder than BRAKES: its path, but at the times
    of a vehicle that brakes as hard as it can. None for every other plan. A plan has a row for each of its poses, as
    seen from the vehicle: seconds from now, x, y and heading.

    AlpaSim's controller looks for the control that takes the vehicle closest to where the plan is in one to two seconds.
    If the plan is to stand at once, turning away takes it closer than braking alone does: from 25 m/s, it came to rest
    6 m to the side."""
    t, x, y, yaw = np.vstack([np.zeros(4), plan[plan[:, 0] > 0]]).T
    yaw = np.unwrap(yaw)
    way = np.concatenate([[0.0], np.cumsum(np.diff(x) * np.cos(yaw[1:]) + np.diff(y) * np.sin(yaw[1:]))])
    when = np.arange(21) / 10
    planned, braking = np.interp(when, t, way), np.minimum(when, speed / BRAKES)
    possible = np.maximum(planned, speed * braking - BRAKES * braking ** 2 / 2)
    if (possible - planned)[10:].max() < 0.05:
        return None
    onward = np.concatenate([[True], way[1:] > np.maximum.accumulate(way)[:-1]])
    way, x, y, yaw = way[onward], x[onward], y[onward], yaw[onward]
    straight_on = np.maximum(possible - way[-1], 0.0)
    return np.stack([when, np.interp(possible, way, x) + straight_on * math.cos(yaw[-1]),
                     np.interp(possible, way, y) + straight_on * math.sin(yaw[-1]), np.interp(possible, way, yaw)], 1)


def controller():
    """AlpaSim's controller, but one that ends with whoever has started it, does not give up so soon (ITERATIONS), and is
    never asked to brake harder than a vehicle can (BRAKES)."""
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)
    from alpasim_controller.mpc_impl import nonlinear_mpc

    solver, driver = nonlinear_mpc.do_mpc.controller.MPC, nonlinear_mpc.NonlinearMPC
    setup, control = solver.setup, driver._compute_control

    def patient(self):
        self.settings.nlpsol_opts["ipopt.max_iter"] = ITERATIONS
        setup(self)

    def possible(self, asked):
        plan, now = asked.reference_trajectory, asked.timestamp_us
        rows = np.column_stack([(plan.timestamps_us.astype(np.int64) - now) / 1e6, plan.positions[:, :2], plan.yaws])
        rows = as_late_as_possible(rows.astype(float), max(0.0, float(asked.state[3])))
        if rows is not None:
            t, x, y, yaw = rows.T
            nothing = np.zeros_like(yaw)
            asked.reference_trajectory = type(plan)(
                (now + t * 1e6).round().astype(np.uint64), np.column_stack([x, y, nothing]).astype(np.float32),
                np.column_stack([nothing, nothing, np.sin(yaw / 2), np.cos(yaw / 2)]).astype(np.float32))
        return control(self, asked)

    solver.setup, driver._compute_control = patient, possible
    sys.argv[:2] = ["controller"]
    runpy.run_module("alpasim_controller.server", run_name="__main__")


def leave(status: int):
    """End at once, with every process that AlpaSim or this program has started. AlpaSim's own way of
    stopping waits half a minute for results that nobody will send."""
    for child in multiprocessing.active_children():
        child.kill()
    sys.stderr.flush()
    os._exit(status)                                    # the controllers end with this process


def main():
    if sys.argv[1:] == ["--version"]:
        print(simulator_version())
        return
    if sys.argv[1:2] == ["--controller"]:
        controller()
        return
    parent = os.getppid()
    signal.signal(signal.SIGTERM, lambda *_: leave(1))
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)          # ends with closed_loop.py, however that ends
    if os.getppid() != parent:
        sys.exit("closed_loop.py is gone")
    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)                                       # what anybody else prints is not for closed_loop.py
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(asctime)s %(name)s: %(message)s")
    with open(sys.argv[1]) as fh:
        job = json.load(fh)
    try:
        asyncio.new_event_loop().run_until_complete(
            drive(job, lambda what: print(json.dumps(what), file=out, flush=True)))
    except Exception:
        traceback.print_exc()
        leave(1)
    leave(0)


if __name__ == "__main__":
    main()
