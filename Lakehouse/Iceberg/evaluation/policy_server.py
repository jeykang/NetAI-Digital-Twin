#!/usr/bin/env python3
"""Runs one policy as a server, so that it can keep its own Python, its own libraries and its own
machine. It answers EgodriverService, the protocol in which AlpaSim asks a policy for a plan:

    python policy_server.py --policy route_idm --port 6000

The open-loop evaluator (policy_client.py) and the simulator (closed_loop.py) ask the same server:
a policy is connected once, is the same program in both, and gets the same Observation in both.
What differs is what the caller has. AlpaSim sends the last 16 boxes of an actor, the evaluator
all of them.

When the policy fails, the answer ends the session and says why, in its debug information. AlpaSim
stops the drive then and keeps the answer in its log, so that a drive which the policy itself
ended is told apart from one that the simulator could not finish. What counts as a failure is the
same as in the open-loop evaluator: an error, no plan, too few points, a value that is no number.

A policy that needs a lidar cannot run here yet: the protocol has no message for one.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import sys
import threading
import time
import traceback
from concurrent import futures
from typing import Dict, List, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import grpc                                                     # noqa: E402
import numpy as np                                              # noqa: E402

import protocol as wire                                         # noqa: E402
import provenance                                               # noqa: E402
from frames import Frame, heading, turned, yaw_of               # noqa: E402
from metrics import vehicle_headings                            # noqa: E402
from policies import load                                       # noqa: E402
from scenario import (HISTORY_S, AgentBox, EgoState, Observation, Scenario,     # noqa: E402
                      derive_seed)

IMAGES_US = 10_000_000          # how long an image is kept
POSE_AGE_US = 100_000           # how old the pose may be that an observation is placed with


class Images:
    """The images that have arrived so far, as a SensorReader."""

    def __init__(self, received: Dict[str, list], max_t_us: int):
        self._received, self.max_t_us = received, max_t_us

    def available(self) -> Sequence[str]:
        return list(self._received)

    def _find(self, camera: str, t_us: Sequence[int]) -> list:
        if any(t > self.max_t_us for t in t_us):
            raise ValueError(f"{camera}: request past decision time {self.max_t_us}")
        if camera not in self._received:
            # Not a ValueError: policies take that one for a decision without enough history.
            raise LookupError(f"{camera} is not among the cameras that send images: {self.available()}")
        found = [next((f for f in reversed(self._received[camera]) if f[0] <= t), None) for t in t_us]
        return [] if None in found else found

    def frame_times(self, camera: str, t_us: Sequence[int]) -> List[int]:
        return [f[0] for f in self._find(camera, t_us)]

    def frames(self, camera: str, t_us: Sequence[int]) -> list:
        return [_decoded(f) for f in self._find(camera, t_us)]


def _decoded(frame: list) -> np.ndarray:
    """The image of [time, bytes, image or None] as RGB. It is decoded once."""
    if frame[2] is None:
        try:
            import cv2
        except ImportError:
            import io

            from PIL import Image

            frame[2] = np.asarray(Image.open(io.BytesIO(frame[1])).convert("RGB"))
        else:
            image = cv2.imdecode(np.frombuffer(frame[1], np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError(f"the image from {frame[0]} us cannot be decoded")
            frame[2] = image[:, :, ::-1].copy()
    return frame[2]


class Session:
    """What a policy has been told in one drive, or for one decision of the open-loop evaluator.

    Positions are kept in the caller's local frame, which stays the same during a session. Route,
    actors and the recorded drive come in the frame of the vehicle, and possibly before its pose
    does, so they are kept as they are until a plan is asked for."""

    def __init__(self, request, horizon_s: float, dt_s: float, single: bool):
        vehicle = request.rollout_spec.vehicle
        # AlpaSim appends when the policy takes over.
        self.clip_id, self.seed = request.debug_info.scene_id.partition("@t0=")[0], request.random_seed
        self.length, self.width = vehicle.bounding_box.size_x, vehicle.bounding_box.size_y
        self.center = vehicle.rig_to_bounding_box.vec.x
        self.cameras = {c.logical_id: wire.camera_of(c) for c in vehicle.available_cameras}
        self.horizon_s, self.dt_s = horizon_s, dt_s
        self.single = single            # one decision for the evaluator, which judges the plan itself
        self.ego: List[EgoState] = []
        self.images: Dict[str, list] = {}
        self.actors = self.route = self.recorded = None
        self._adding = threading.Lock()     # messages of one session can arrive at the same time

    def moved(self, trajectory, states):
        new = []
        for i, p in enumerate(trajectory.poses):
            frame = Frame(wire.position_of(p.pose), wire.attitude_of(p.pose))
            v = states[i].linear_velocity if i < len(states) else wire.common.Vec3()
            a = states[i].linear_acceleration if i < len(states) else wire.common.Vec3()
            x, y, z = map(float, frame.position)
            vx, vy, _ = map(float, frame.matrix @ (v.x, v.y, v.z))
            new.append(EgoState(int(p.timestamp_us), x, y, yaw_of(frame.attitude), vx, vy, z,
                                *frame.attitude, a.x, a.y))
        with self._adding:
            self.ego = sorted(self.ego + new, key=lambda e: e.t_us)

    def received(self, image):
        if image.HasField("image_reference"):
            raise ValueError("images have to come as bytes, not as a reference to a buffer")
        new = [int(image.frame_end_us), image.image_bytes, None]
        with self._adding:
            frames = sorted([*self.images.get(image.logical_id, ()), new], key=lambda f: f[0])
            self.images[image.logical_id] = [f for f in frames if frames[-1][0] - f[0] <= IMAGES_US]

    def _vehicle(self, t_us: int) -> Frame:
        """The frame of the vehicle at that time."""
        e = next((e for e in reversed(self.ego) if e.t_us <= t_us), None)
        if e is None or t_us - e.t_us > POSE_AGE_US:
            raise ValueError(f"no pose of the vehicle at {t_us}")
        return Frame((e.x, e.y, e.z), (e.qx, e.qy, e.qz, e.qw))

    def _boxes(self) -> Dict[str, List[AgentBox]]:
        if self.actors is None:
            return {}
        frame, boxes = self._vehicle(self.actors.timestamp_us), {}
        for actor in self.actors.obstacles:
            poses = actor.trajectory.poses
            boxes[actor.object_id] = [
                AgentBox(int(p.timestamp_us), actor.object_id, float(x), float(y),
                         yaw_of(turned(frame.attitude, wire.attitude_of(p.pose))),
                         actor.aabb.size_x, actor.aabb.size_y, actor.label_class)
                for p, (x, y, _) in zip(poses, frame.out([wire.position_of(p.pose) for p in poses]))]
        return boxes

    def _way(self) -> Optional[list]:
        if self.route is None:
            return None
        # AlpaSim fills up a route that ends with points that are not a number. Beyond the end, there is nothing else.
        points = [q for q in ((p.x, p.y, p.z) for p in self.route.waypoints) if all(map(math.isfinite, q))]
        frame = self._vehicle(self.route.timestamp_us)
        return [(float(x), float(y)) for x, y, _ in frame.out(points)] if points else []

    def observation(self, now_us: int) -> Observation:
        past = [e for e in self.ego if now_us - int(HISTORY_S * 1e6) <= e.t_us <= now_us]
        if not past:
            raise ValueError(f"no pose of the vehicle in the {HISTORY_S} s before {now_us}")
        return Observation(
            clip_id=self.clip_id, dataset="", t0_us=now_us,
            ego_history=past if self.single else _with_speed(past),
            agent_history=self._boxes(), ego_length=self.length, ego_width=self.width, ego_center=self.center,
            horizon_s=self.horizon_s, dt_s=self.dt_s, route=self._way(), cameras=self.cameras,
            sensors=Images(self.images, now_us) if self.images else None,
            seed=(self.seed if self.single else derive_seed(self.seed, now_us)) if self.seed else None)

    def recording(self, now: EgoState) -> Scenario:
        """Where the vehicle is and how the recorded one went on from there, for `replay_human`."""
        if self.recorded is None:
            raise ValueError("the caller does not send the recorded drive")
        frame, ego = self._vehicle(self.recorded.timestamp_us), [now]
        # As far as a plan goes, and a second more for recordings with few poses. A whole one can have thousands.
        until = now.t_us + round((self.horizon_s + 1.0) * 1e6)
        ahead = [p for p in self.recorded.trajectory.poses if now.t_us < p.timestamp_us <= until]
        for p, (x, y, z) in zip(ahead, frame.out([wire.position_of(p.pose) for p in ahead])):
            attitude = turned(frame.attitude, wire.attitude_of(p.pose))
            ego.append(EgoState(int(p.timestamp_us), float(x), float(y), yaw_of(attitude), 0.0, 0.0, float(z), *attitude))
        return Scenario(self.clip_id, "", ego, {}, self.length, self.width, ego_center=self.center)


def _with_speed(past: List[EgoState]) -> List[EgoState]:
    """The same states, with a speed from the positions around it for each that has none.

    AlpaSim 0.134.0 reports zero for as long as it drives the recorded path itself, that is, in the
    history of a policy's first plans. A policy that believed it would brake to a standstill."""
    out = []
    for e in past:
        near = [q for q in past if abs(q.t_us - e.t_us) <= 300_000]
        if math.hypot(e.vx, e.vy) < 1e-3 and len(near) > 1:
            t = [(q.t_us - e.t_us) / 1e6 for q in near]
            vx, vy = np.polyfit(t, [(q.x - e.x, q.y - e.y) for q in near], min(2, len(near) - 1))[-2]
            e = dataclasses.replace(e, vx=float(vx), vy=float(vy))
        out.append(e)
    return out


class Fault(Exception):
    """The policy has failed, not the evaluation. `reason` is one of evaluator.REASONS."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail)
        self.reason, self.detail = reason, detail


class PolicyServer(wire.driver_grpc.EgodriverServiceServicer):
    """One policy for any number of sessions. It plans for one of them at a time."""

    def __init__(self, policy, horizon_s: float, dt_s: float, about: Optional[dict] = None):
        self.policy, self.horizon_s, self.dt_s, self.about = policy, horizon_s, dt_s, about or {}
        self._sessions: Dict[str, Session] = {}
        self._planning = threading.Lock()

    def _session(self, request, context) -> Session:
        session = self._sessions.get(request.session_uuid)
        if session is None:
            context.abort(grpc.StatusCode.NOT_FOUND, f"there is no session {request.session_uuid!r}")
        return session

    def start_session(self, request, context):
        asked = dict(context.invocation_metadata())
        single = wire.HORIZON_KEY in asked
        self._sessions[request.session_uuid] = Session(
            request, float(asked[wire.HORIZON_KEY]) if single else self.horizon_s,
            float(asked[wire.STEP_KEY]) if single else self.dt_s, single)
        return wire.common.SessionRequestStatus()

    def close_session(self, request, context):
        self._sessions.pop(request.session_uuid, None)
        return wire.common.Empty()

    def submit_egomotion_observation(self, request, context):
        self._session(request, context).moved(request.trajectory, request.dynamic_states)
        return wire.common.Empty()

    def submit_image_observation(self, request, context):
        self._session(request, context).received(request.camera_image)
        return wire.common.Empty()

    def submit_vectorized_observation(self, request, context):
        self._session(request, context).actors = request
        return wire.common.Empty()

    def submit_route(self, request, context):
        self._session(request, context).route = request.route
        return wire.common.Empty()

    def submit_recording_ground_truth(self, request, context):
        if getattr(self.policy, "needs_scenario", False):       # nobody else gets to see the future
            self._session(request, context).recorded = request.ground_truth
        return wire.common.Empty()

    def submit_navigation(self, request, context):
        return wire.common.Empty()                              # no policy here takes text yet

    def get_version(self, request, context):
        return wire.common.VersionId(version_id=self.policy.name, git_hash=json.dumps({**self.about, "memory": provenance.memory()}))

    def drive(self, request, context):
        session = self._session(request, context)
        observation, answer = session.observation(request.time_now_us), wire.driver.DriveResponse()
        started = time.time()
        try:
            plan, said = self._plan(session, observation), {}
        except Fault as fault:
            plan, said = None, {wire.FAULT: fault.reason, wire.DETAIL: fault.detail}
        said["plan_s"] = round(time.time() - started, 6)
        answer.debug_info.unstructured_debug_info = json.dumps(said).encode()
        if plan is None:
            answer.terminate_session = True
            return answer
        e, points = observation.ego_state, [(0.0, 0.0), *plan]
        c, s = math.cos(e.yaw), math.sin(e.yaw)
        finite = all(math.isfinite(v) for point in plan for v in point)
        turns = [0.0, *vehicle_headings(points, 0.0)] if finite else [0.0] * len(points)
        for k, ((x, y), turn) in enumerate(zip(points, turns)):
            answer.trajectory.poses.add(
                timestamp_us=request.time_now_us + round(k * session.dt_s * 1e6),
                pose=wire.pose((e.x + c * x - s * y, e.y + s * x + c * y, e.z), heading(e.yaw + turn)))
        return answer

    def _plan(self, session: Session, observation: Observation) -> list:
        steps = observation.n_steps
        future = [session.recording(observation.ego_state)] if getattr(self.policy, "needs_scenario", False) else []
        try:
            with self._planning:
                plan = self.policy.plan(observation, *future)
        except Exception as error:
            traceback.print_exc()                               # for whoever has to repair it (policy.log)
            raise Fault("plan_failed", f"{type(error).__name__}: {error}"[:300]) from error
        if plan is None:
            raise Fault("no_plan")
        try:
            plan = [(float(x), float(y)) for x, y in list(plan)[:steps]]
        except (TypeError, ValueError) as error:
            raise Fault("bad_plan", f"{type(error).__name__}: {error}"[:300]) from error
        if not session.single:
            if len(plan) < steps:
                raise Fault("short_plan", f"{len(plan)} of {steps} waypoints")
            if not all(math.isfinite(v) for point in plan for v in point):
                raise Fault("bad_plan", f"a waypoint is not finite: {plan}"[:300])
        return plan


def serve(servicer: PolicyServer, host: str = "127.0.0.1", port: int = 0, threads: int = 16):
    """Start answering. Returns (gRPC server, address)."""
    server = grpc.server(futures.ThreadPoolExecutor(threads), options=wire.OPTIONS)
    wire.driver_grpc.add_EgodriverServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port(f"{host}:{port}")
    server.start()
    return server, f"{host}:{port}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--policy", required=True, help="name of its sheet in registry/policies/, or module:Class")
    ap.add_argument("--host", default="127.0.0.1",
                    help="0.0.0.0 to be reachable from other machines. There is no password, so only do that in "
                         "a network you trust")
    ap.add_argument("--port", type=int, default=0, help="0 takes a free one")
    ap.add_argument("--address-file", help="write host:port here once the policy is ready")
    ap.add_argument("--horizon-s", type=float, help="how far ahead a plan reaches in closed loop (sheet, or 4)")
    ap.add_argument("--dt-s", type=float, help="time between the points of such a plan (sheet, or 0.1)")
    ap.add_argument("--parent", type=int, help="stop when the parent is no longer the process with this id")
    a = ap.parse_args()

    code, asked = a.policy, {}
    if ":" not in code:
        import registry                                         # needs PyYAML, which not every policy has

        sheet = registry.policy(code)
        code, asked = sheet["code"], sheet["closed_loop"]
    policy = load(code)
    about = {"code_sha256": provenance.code()["code_sha256"], "weights": provenance.weights(policy),
             **{k: v for k, v in provenance.machine().items() if k in ("machine", "python")}}
    server, address = serve(PolicyServer(policy, a.horizon_s or asked.get("horizon_s", 4.0),
                                         a.dt_s or asked.get("step_s", 0.1), about), a.host, a.port)
    print(f"{policy.name} answers at {address}", flush=True)
    wire.stay(server, address, a.address_file, a.parent)


if __name__ == "__main__":
    main()
