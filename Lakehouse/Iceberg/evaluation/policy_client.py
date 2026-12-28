#!/usr/bin/env python3
"""The other end of policy_server.py: a policy in another process, which the open-loop evaluator uses
like one in its own.

    with served("policies:RouteIDM") as address:
        evaluator.score_decision(RemotePolicy("route_idm", address), scenario, t0_us)

A server that is not ours works too, as long as it answers AlpaSim's EgodriverService with a
trajectory. It will not know which horizon was asked for, though.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Dict, List, Optional, Sequence, Tuple

import grpc
import numpy as np

import protocol as wire
from frames import Frame, back, heading, turned, yaw_of
from policies import Policy, NoPlan
from scenario import Observation

HERE = os.path.dirname(os.path.abspath(__file__))
HEIGHT_M = 1.6                  # of a box: the datasets here do not say, and no policy asks


class RemotePolicy(Policy):
    """Every decision is a session of its own, in a frame that starts at the vehicle and points where
    it points: in map coordinates, the 32-bit positions of the protocol would be too coarse.

    `images`: (camera, number of images, seconds between them) for each camera that the policy looks
    at. The protocol has no way to ask for an image, so all of them are sent along."""

    # Where the vehicle is in the frame of the session, and its heading there. In AlpaSim it is not at the
    # start of that frame, so a policy that takes the one for the other goes wrong only there. The input
    # check moves it to find that out before (check_policy.py).
    start: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    plan_s: Optional[float] = None              # what the last plan took, as the server has measured it

    def __init__(self, name: str, address: str, images: Sequence[Tuple[str, int, float]] = ()):
        self.name, self.address, self.images = name, address, tuple(images)
        self.needs_sensors = bool(self.images)
        self._stub = None

    def __getstate__(self):                     # a connection cannot go to another process
        return {**self.__dict__, "_stub": None}

    def _ask(self, method: str, message, metadata=None, timeout: Optional[float] = None):
        if self._stub is None:
            self._stub = wire.driver_grpc.EgodriverServiceStub(
                grpc.insecure_channel(self.address, options=wire.OPTIONS))
        try:
            return getattr(self._stub, method)(message, metadata=metadata, timeout=timeout)
        except grpc.RpcError as error:
            # UNKNOWN is an error in the server that the policy has no part in: this case cannot be
            # answered. Anything else means that the server is gone or is not the one that was started.
            code, text = error.code(), f"{self.name} at {self.address}: {method}: {error.details()}"
            raise NoPlan(text, "clip_failed" if code == grpc.StatusCode.UNKNOWN else None) from error

    def about(self) -> dict:
        """What the server says of itself: name, weights, code, machine."""
        version = self._ask("get_version", wire.common.Empty(), timeout=60)
        try:
            told = json.loads(version.git_hash)
        except ValueError:
            told = {"version": version.git_hash}
        return {"name": version.version_id, **told}

    def plan(self, obs: Observation) -> Optional[List[Tuple[float, float]]]:
        key = uuid.uuid4().hex
        try:
            # The protocol counts time from zero up. A dataset may count from the middle of a clip.
            first = min([obs.ego_history[0].t_us, *(boxes[0].t_us for boxes in obs.agent_history.values())])
            later, local = max(0, -first), self._frame(obs)
            opening, messages = _opening(obs, key), [*_told(obs, later, local), *self._seen(obs, later)]
        except NoPlan:
            raise
        except Exception as error:              # nobody has asked the policy yet, so it is not to blame
            raise NoPlan(f"{type(error).__name__}: {error}", "clip_failed") from error
        now_us = obs.t0_us + later
        self._ask("start_session", opening, metadata=(
            (wire.HORIZON_KEY, str(float(obs.horizon_s))), (wire.STEP_KEY, str(float(obs.dt_s)))))
        try:
            for method, message in messages:
                message.session_uuid = key
                self._ask(method, message)
            answer = self._ask("drive", wire.driver.DriveRequest(
                session_uuid=key, time_now_us=now_us, time_query_us=now_us + round(obs.dt_s * 1e6)))
        finally:
            self._ask("close_session", wire.driver.DriveSessionCloseRequest(session_uuid=key))
        said = _said(answer)
        self.plan_s = said["plan_s"] if isinstance(said.get("plan_s"), (int, float)) else None
        if answer.terminate_session:
            raise NoPlan(said.get(wire.DETAIL, "the policy ended the session"), said.get(wire.FAULT, "plan_failed"))
        return _points(answer.trajectory.poses, now_us, obs, Frame((*self.start[:2], 0.0), heading(self.start[2])))

    def _frame(self, obs: Observation) -> Frame:
        """The frame of the session, in the world."""
        now, (x, y, yaw) = obs.ego_state, self.start
        turn = heading(now.yaw - yaw)
        return Frame(Frame((now.x, now.y, now.z), turn).out([(-x, -y, 0.0)])[0], turn)

    def _seen(self, obs: Observation, later: int):
        """The images of the cameras in `self.images`, without loss: the policy gets the same pixels
        as in this process."""
        for camera, n, spacing_s in self.images:
            import cv2                          # here, so that nobody needs it who sends no images

            wanted = [obs.t0_us - round((n - 1 - k) * spacing_s * 1e6) for k in range(n)]
            try:
                times = obs.sensors.frame_times(camera, wanted) if obs.sensors else []
                images = obs.sensors.frames(camera, wanted) if len(times) == n else []
            except (KeyError, ValueError) as error:
                raise NoPlan(f"{camera}: {error}", "no_images") from error
            if len(images) != n:
                raise NoPlan(f"{camera}: {len(images)} of {n} images", "no_images")
            for t_us, image in dict(zip(times, images)).items():
                done, data = cv2.imencode(".png", np.asarray(image)[:, :, ::-1], [cv2.IMWRITE_PNG_COMPRESSION, 1])
                if not done:
                    raise NoPlan(f"{camera}: the image from {t_us} us cannot be sent", "clip_failed")
                yield "submit_image_observation", wire.driver.RolloutCameraImage(
                    camera_image=wire.driver.RolloutCameraImage.CameraImage(
                        frame_start_us=t_us + later, frame_end_us=t_us + later, logical_id=camera,
                        image_bytes=data.tobytes()))


def _said(answer) -> dict:
    """What the server says beside the plan. One that is not ours may put anything there."""
    try:
        said = json.loads(answer.debug_info.unstructured_debug_info or b"{}")
    except ValueError:
        return {}
    return said if isinstance(said, dict) else {}


def _points(poses, now_us: int, obs: Observation, vehicle: Frame) -> List[Tuple[float, float]]:
    """The plan at the times that were asked for, as far as the answer reaches, seen from the vehicle.
    `vehicle` is its frame in the one of the session."""
    times = [int(p.timestamp_us) for p in poses]
    wanted = [now_us + round((k + 1) * obs.dt_s * 1e6) for k in range(obs.n_steps)]
    wanted = [t for t in wanted if times and t <= times[-1]]
    x, y = (np.interp(wanted, times, [getattr(p.pose.vec, axis) for p in poses]) for axis in "xy")
    return [(float(a), float(b)) for a, b, _ in vehicle.into(np.column_stack([x, y, np.zeros(len(wanted))]))]


def _opening(obs: Observation, key: str):
    vehicle = wire.driver.DriveSessionRequest.RolloutSpec.VehicleDefinition(
        available_cameras=[wire.camera_message(c) for c in obs.cameras.values()],
        bounding_box=wire.common.AABB(size_x=obs.ego_length, size_y=obs.ego_width, size_z=HEIGHT_M),
        rig_to_bounding_box=wire.pose((obs.ego_center, 0.0, HEIGHT_M / 2), heading(0.0)))
    return wire.driver.DriveSessionRequest(
        session_uuid=key, random_seed=obs.seed or 0,
        debug_info=wire.driver.DriveSessionRequest.DebugInfo(scene_id=obs.clip_id),
        rollout_spec=wire.driver.DriveSessionRequest.RolloutSpec(vehicle=vehicle))


def _attitude(e) -> tuple:
    """The rotation of the vehicle. An adapter without heights gives the yaw alone."""
    q = (e.qx, e.qy, e.qz, e.qw)
    return q if abs(np.remainder(yaw_of(q) - e.yaw + np.pi, 2 * np.pi) - np.pi) < 1e-3 else heading(e.yaw)


def _told(obs: Observation, later: int, local: Frame):
    """The messages that say where the vehicle, the others and the route are. `local` is the frame of the
    session, in the world."""
    now = obs.ego_state
    motion = wire.driver.RolloutEgoTrajectory()
    for e in obs.ego_history:
        q = _attitude(e)
        motion.trajectory.poses.add(timestamp_us=e.t_us + later, pose=wire.pose(
            local.into((e.x, e.y, e.z))[0], turned(back(local.attitude), q)))
        motion.dynamic_states.add(
            linear_velocity=wire.vector(Frame((0.0, 0.0, 0.0), q).into((e.vx, e.vy, 0.0))[0]),
            linear_acceleration=wire.common.Vec3(x=e.ax, y=e.ay))
    yield "submit_egomotion_observation", motion

    vehicle = Frame((now.x, now.y, now.z), _attitude(now))
    others = wire.driver.VectorizedObservation(timestamp_us=obs.t0_us + later)
    for track, boxes in obs.agent_history.items():
        last = boxes[-1]
        actor = others.obstacles.add(object_id=track, label_class=last.label, aabb=wire.common.AABB(
            size_x=last.length, size_y=last.width, size_z=HEIGHT_M))
        for b, place in zip(boxes, vehicle.into([(b.x, b.y, now.z) for b in boxes])):
            actor.trajectory.poses.add(timestamp_us=b.t_us + later, pose=wire.pose(
                place, turned(back(vehicle.attitude), heading(b.yaw))))
    yield "submit_vectorized_observation", others
    if obs.route is not None:
        yield "submit_route", wire.driver.RouteRequest(route=wire.driver.Route(
            timestamp_us=obs.t0_us + later,
            waypoints=map(wire.vector, vehicle.into([(x, y, now.z) for x, y in obs.route]))))


def served(code: str, *, python: Optional[str] = None, horizon_s: float = 4.0, dt_s: float = 0.1,
           log: Optional[str] = None, environment: Optional[Dict[str, str]] = None, wait_s: float = 1200.0):
    """Start policy_server.py for the policy `module:Class` and give its address, until the block ends.
    `python` is the interpreter that has the policy's libraries."""
    return started(f"the server of {code}", [
        python or sys.executable, os.path.join(HERE, "policy_server.py"), "--policy", code,
        "--horizon-s", str(horizon_s), "--dt-s", str(dt_s)], log=log, environment=environment, wait_s=wait_s)


@contextlib.contextmanager
def started(what: str, command: List[str], *, log: Optional[str] = None,
            environment: Optional[Dict[str, str]] = None, wait_s: float = 1200.0):
    """Start one of our servers and give its address, until the block ends. It stops with this
    process, however that comes to its end (protocol.stay)."""
    with tempfile.TemporaryDirectory(prefix="server-") as folder:
        address_file, log = os.path.join(folder, "address"), log or os.path.join(folder, "log")
        with open(log, "ab") as out:
            server = subprocess.Popen([*command, "--address-file", address_file, "--parent", str(os.getpid())],
                                      stdout=out, stderr=out, env={**os.environ, **(environment or {})})
        try:
            end = time.monotonic() + wait_s
            while not os.path.exists(address_file):
                if server.poll() is not None or time.monotonic() > end:
                    with open(log, errors="replace") as said:
                        why = said.read()[-2000:].strip()
                    raise RuntimeError(f"{what} " + (
                        f"is not ready after {wait_s:.0f} s" if server.poll() is None else
                        f"has stopped with exit code {server.returncode}") + f": {why}")
                time.sleep(0.05)
            with open(address_file) as fh:
                yield fh.read()
        finally:
            server.terminate()
            try:
                server.wait(20)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
