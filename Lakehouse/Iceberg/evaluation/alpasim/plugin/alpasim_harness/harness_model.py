# SPDX-License-Identifier: Apache-2.0
"""Run this project's `Policy` objects inside AlpaSim, unmodified.

Purpose is validation, not deployment: MF-PDMS is open-loop and dataset-agnostic by
design, and AlpaSim is closed-loop and locked to NuRec scenes. Driving the SAME policy
through both is what yields a per-clip correlation between the cheap metric and a
closed-loop score — the external anchor MF-PDMS otherwise lacks (see ../ALPASIM.md).

Implemented as an AlpaSim **plugin** (entry-point `alpasim.models`), so nothing in the
AlpaSim checkout is modified and nothing here depends on AlpaSim internals beyond the
documented `BaseTrajectoryModel` contract.

IMPORTANT — what does and does not transfer:
  AlpaSim's `PredictionInput` carries cameras, command, speed, acceleration and ego
  pose history. It deliberately does NOT carry ground-truth agent boxes, because in
  closed-loop the policy is expected to perceive them. Our `Observation` does carry
  `agent_history`. So:
    * ego-only policies (stationary, constant_velocity, constant_turn_rate) transfer
      exactly;
    * camera policies (VaVAM, Alpamayo) transfer exactly;
    * track-consuming policies (reactive_idm) CANNOT transfer faithfully — they are
      given an empty agent set here and will behave as their track-free fallback.
      They are excluded rather than silently degraded; see HARNESS_POLICY_DENY.

What AlpaSim hands over (0.134.0; the same in every release up to 0.224.0): a pose is a
`PoseAtTime` message with `timestamp_us`, `pose.vec` and `pose.quat`, a camera frame is a
(timestamp_us, image) pair. Anything else stops the rollout with an error. A policy that is
given a made-up position, speed or time still drives, and its score means nothing.
"""
from __future__ import annotations

import importlib
import logging
import math
import os
from typing import Any

import numpy as np
import torch
from alpasim_driver.models.base import (
    BaseTrajectoryModel,
    DriveCommand,
    ModelPrediction,
    PredictionInput,
)
from alpasim_driver.schema import ModelConfig

logger = logging.getLogger(__name__)

# Which bridge drove a rollout. Raise it with every change of what a policy is given or of how
# its plan is handed back: evaluation/rollouts.py reads it from the driver's log, so that
# rollouts of different bridges are not compared. A bridge that logs no version is an older
# one, which did not find the poses in AlpaSim's messages.
BRIDGE_VERSION = 3
# The run's own folder as the driver sees it (`output_dir` in configs/driver/harness.yaml).
DRIVER_DIR = "/mnt/output/driver"

# AlpaSim's `vavam_configs`, on which configs/driver/harness.yaml builds, simulates nuPlan's front
# camera for VaVAM, under the name of NVIDIA's. The policy asks for it by nuPlan's name.
SAME_CAMERA = {"cam_f0": "camera_front_wide_120fov"}

# Policies that read ground-truth agent tracks cannot be run faithfully here.
HARNESS_POLICY_DENY = {"reactive_idm", "replay_human"}


class _AlpaSimSensorReader:
    """Adapts AlpaSim's decoded frames to the harness SensorReader contract.

    The harness reader is history-bounded by construction; AlpaSim only ever hands
    over frames at or before the decision time, so the bound is satisfied inherently.
    """

    def __init__(self, camera_images, t0_us: int):
        self._by_cam = {**{name: camera_images[theirs] for name, theirs in SAME_CAMERA.items()
                           if theirs in camera_images}, **camera_images}
        self.max_t_us = t0_us

    def available(self):
        return list(self._by_cam)

    def _history_frames(self, camera: str, t_us):
        """(capture time, image) of the newest frame at or before each requested time."""
        if any(t > self.max_t_us for t in t_us):
            raise ValueError(f"{camera}: request past decision time {self.max_t_us}")
        # Not a ValueError: policies take that for a decision without enough history and
        # return no plan, and the vehicle would stand still for the whole rollout.
        if camera not in self._by_cam:
            raise LookupError(f"{camera} is not among the cameras AlpaSim delivers "
                              f"({self.available()}; inference.use_cameras in the driver config)")
        try:
            history = [(int(t), image) for t, image in self._by_cam[camera]]
        except (TypeError, ValueError) as e:
            raise TypeError(f"{camera}: AlpaSim's frames are not (timestamp_us, image) pairs: {e}") from e
        selected = []
        for t in t_us:
            frame = max((f for f in history if f[0] <= t), key=lambda f: f[0], default=None)
            if frame is None:
                return []
            selected.append(frame)
        return selected

    def frame_times(self, camera: str, t_us):
        return [t for t, _ in self._history_frames(camera, t_us)]

    def frames(self, camera: str, t_us):
        out = []
        for _, img in self._history_frames(camera, t_us):
            if isinstance(img, torch.Tensor):
                img = img.detach().cpu().numpy()
            img = np.asarray(img)
            if img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
                raise TypeError(f"{camera}: AlpaSim's image is {img.dtype} {img.shape}, not HxWx3 uint8")
            out.append(img)
        return out

    def lidar(self, t_us: int, sensor: str = "lidar_top_360fov"):
        return None            # AlpaSim's NuRec path renders cameras only


class HarnessPolicyModel(BaseTrajectoryModel):
    """AlpaSim model that delegates to a harness `Policy`.

    Selected with `model_cfg.checkpoint_path` holding the policy spec, either a
    builtin name (`constant_velocity`) or `module:Class` (`policy_vavam:VaVAMPolicy`),
    matching run_eval.py's `--policy` syntax exactly so the same string names the same
    policy in both systems.
    """

    def __init__(self, policy_spec: str, device: torch.device,
                 camera_ids: list[str], context_length: int,
                 output_frequency_hz: int):
        import sys
        # The driver runs in a container that receives NO environment from the
        # wizard (verified in the generated docker-compose: driver-0 has no `env`).
        # `repo/data/drivers` is mounted at /mnt/drivers, so the harness sources are
        # staged there and that is the in-container default. HARNESS_DIR still wins
        # when the bridge is used outside a container.
        harness_dir = os.environ.get("HARNESS_DIR") or "/mnt/drivers/harness"
        if harness_dir and os.path.isdir(harness_dir) and harness_dir not in sys.path:
            sys.path.insert(0, harness_dir)
        self._policy = self._build_policy(policy_spec)
        from metrics import vehicle_headings
        self._headings = vehicle_headings
        self._device = device
        self._camera_ids = list(camera_ids)
        self._context_length = int(context_length or 1)
        self._freq = int(output_frequency_hz or 2)
        self._log_version(getattr(self._policy, "name", policy_spec))

    @staticmethod
    def _log_version(policy_name: str) -> None:
        """Say in the driver's log which bridge drives. Also in a file in the run's folder,
        because a local run keeps its log only when the console output is redirected."""
        line = f"policy bridge version {BRIDGE_VERSION}, wrapping {policy_name}"
        logger.info(line)
        if os.path.isdir(DRIVER_DIR):
            try:
                with open(os.path.join(DRIVER_DIR, "policy-bridge.log"), "a") as fh:
                    fh.write(line + "\n")
            except OSError as e:
                logger.warning("bridge: its version is in this log only: %s", e)

    @staticmethod
    def _build_policy(spec: str):
        import policies as P
        name = spec.strip()
        if name in HARNESS_POLICY_DENY:
            raise ValueError(
                f"policy '{name}' consumes ground-truth agent tracks, which AlpaSim "
                "does not provide; it cannot be validated closed-loop. See module docstring.")
        if name in P.BUILTIN:
            return P.BUILTIN[name]()
        if ":" not in name:
            raise ValueError(f"unknown policy '{name}'; use a builtin or module:Class")
        mod, cls = name.split(":", 1)
        return getattr(importlib.import_module(mod), cls)()

    @classmethod
    def from_config(cls, model_cfg: ModelConfig, device: torch.device,
                    camera_ids: list[str], context_length: int | None,
                    output_frequency_hz: int) -> "HarnessPolicyModel":
        spec = os.environ.get("HARNESS_POLICY") or model_cfg.checkpoint_path
        return cls(spec, device, camera_ids, context_length or 1, output_frequency_hz)

    def _encode_command(self, command: DriveCommand) -> Any:
        # The harness Observation has no command channel; policies assume STRAIGHT.
        return int(command)

    @staticmethod
    def _pose(p) -> tuple:
        """(t_us, x, y, z, qx, qy, qz, qw) of one entry of ego_pose_history: the vehicle in
        AlpaSim's local frame."""
        try:
            t_us, v, q = int(p.timestamp_us), p.pose.vec, p.pose.quat
            xyz, quat = [float(c) for c in (v.x, v.y, v.z)], [float(c) for c in (q.x, q.y, q.z, q.w)]
        except AttributeError as e:
            raise TypeError("ego_pose_history does not hold PoseAtTime messages with timestamp_us, "
                            f"pose.vec and pose.quat, but {type(p).__name__}: {e}") from e
        norm = math.hypot(*quat)
        if not all(map(math.isfinite, (*xyz, norm))) or norm < 1e-6:
            raise ValueError(f"AlpaSim's pose at {t_us} us is not usable: position {xyz}, rotation {quat}")
        return (t_us, *xyz, *(c / norm for c in quat))

    def _observation(self, pi: PredictionInput):
        """PredictionInput -> harness Observation, with NO agent tracks (see docstring)."""
        from scenario import EgoState, Observation

        poses = [self._pose(p) for p in pi.ego_pose_history]
        if not poses:
            raise ValueError("AlpaSim supplied an empty ego_pose_history")
        hist = []
        for (t_us, x, y, z, qx, qy, qz, qw), after in zip(poses, [*poses[1:], poses[-1]]):
            yaw = math.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
            # AlpaSim gives the speed of now only: earlier ones follow from the next pose.
            dt = (after[0] - t_us) / 1e6
            vx, vy = ((after[1] - x) / dt, (after[2] - y) / dt) if dt > 0 else (0.0, 0.0)
            hist.append(EgoState(t_us, x, y, yaw, vx, vy, z, qx, qy, qz, qw))

        # speed/acceleration arrive as scalars in the rig frame; project onto heading.
        # While AlpaSim forces the recorded trajectory (force_gt_duration_us, 3 s in our runs) its
        # dynamic state reports zero speed, and `_get_speed_and_acceleration` documents a
        # finite-difference fallback for that case but does not implement it. A policy that reads
        # speed then plans to stand still at handover and AlpaSim brakes to a crawl (every
        # constant_velocity rollout of a bridge before version 3). Fall back to the ego's own pose
        # history over the last ~0.5 s.
        e = hist[-1]
        speed = float(pi.speed)
        if speed < 1e-3 and len(hist) >= 2:
            ref = next((h for h in reversed(hist[:-1]) if e.t_us - h.t_us >= 500_000), hist[0])
            dt = (e.t_us - ref.t_us) / 1e6
            if dt > 1e-4:
                speed = float(np.hypot(e.x - ref.x, e.y - ref.y) / dt)
                if speed > 0.05:
                    logger.info("bridge: AlpaSim reported zero speed; %.2f m/s from the pose history", speed)
        vx = speed * float(np.cos(e.yaw))
        vy = speed * float(np.sin(e.yaw))
        hist[-1] = EgoState(e.t_us, e.x, e.y, e.yaw, vx, vy, e.z,
                            e.qx, e.qy, e.qz, e.qw, float(pi.acceleration), 0.0)

        t0 = hist[-1].t_us
        horizon_s = float(os.environ.get("EVAL_HORIZON_S", "4.0"))
        return Observation(
            clip_id=os.environ.get("ALPASIM_SCENE", "alpasim"),
            dataset="alpasim_nurec", t0_us=t0,
            ego_history=hist, agent_history={},          # deliberately empty
            # AlpaSim tells a model nothing about the vehicle's box: the size is the usual car's,
            # and ego_center keeps its default. Only policies that read actor tracks use them.
            ego_length=4.87, ego_width=2.12,
            horizon_s=horizon_s, dt_s=1.0 / self._freq,
            sensors=_AlpaSimSensorReader(pi.camera_images, t0),
        )

    def predict(self, prediction_input: PredictionInput) -> ModelPrediction:
        try:
            obs = self._observation(prediction_input)
        except Exception:
            logger.exception("bridge failed building Observation")
            raise
        n = obs.n_steps
        try:
            traj = self._policy.plan(obs)
        except Exception:
            logger.exception("policy.plan raised")
            raise
        logger.info("bridge: n_steps=%d horizon=%.2f dt=%.3f traj_len=%s speed=%.2f hist=%d",
                    n, obs.horizon_s, obs.dt_s,
                    "None" if traj is None else len(traj),
                    float(prediction_input.speed), len(prediction_input.ego_pose_history))
        if n <= 0:
            raise ValueError(f"bridge computed n_steps={n} (horizon={obs.horizon_s}, dt={obs.dt_s})")
        if traj is None:
            logger.warning("bridge: the policy returned no plan, the vehicle is told to stand still")
            traj = [(0.0, 0.0)] * n                      # refuse to move rather than guess
        plan = [(float(x), float(y)) for x, y in list(traj)[:n]]
        if len(plan) < n or not np.isfinite(plan).all():
            raise ValueError(f"the policy's plan has {len(plan)} of {n} points or a value that is not finite: {plan}")
        # The controller follows the plan's headings as well as its positions. They are the ones the
        # open-loop metrics give the same plan, which starts at the vehicle, facing along x.
        headings = self._headings([(0.0, 0.0), *plan], 0.0)
        return ModelPrediction.from_planar(np.array(plan), np.array(headings))

    @property
    def camera_ids(self) -> list[str]:
        return self._camera_ids

    @property
    def context_length(self) -> int:
        return self._context_length

    @property
    def output_frequency_hz(self) -> int:
        return self._freq
