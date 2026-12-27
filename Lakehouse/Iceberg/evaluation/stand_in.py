#!/usr/bin/env python3
"""Drawn images in the place of photographs: road, edge lines and road users as flat shapes.

They test the way of an image from the camera to the policy and back into the scene: the time it
belongs to, the camera's position, the order of colours, the reaction of the picture to where
the policy drives. They are no substitute for a rendered street: a model trained on photographs
sees nothing it knows in them.

  draw()          one image; the synthetic dataset uses it for its recordings
  ImageFollower   a policy that drives by these images alone, without boxes and without a route
  this file as a program: a renderer for AlpaSim that draws, on the CPU, in the place of NuRec
      python stand_in.py --dataset synthetic --port 6001
"""
from __future__ import annotations

import argparse
import dataclasses
import math
import os
import sys
from functools import lru_cache
from typing import List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cv2                                  # noqa: E402
import numpy as np                          # noqa: E402

from frames import rotation, yaw_of         # noqa: E402
from policies import Policy, follow_path    # noqa: E402
from scenario import AgentBox, Camera       # noqa: E402

SKY, GROUND, ROAD, EDGE, ACTOR = (205, 220, 235), (95, 135, 80), (105, 105, 105), (255, 255, 255), (200, 40, 40)
LINE_M = 0.2                    # width of an edge line
NEAR_M, FAR_M = 0.5, 90.0       # what is drawn, in metres ahead of the camera
HEIGHT_M = {"person": 1.75}     # of an actor; boxes have none
CAR_HEIGHT_M = 1.5


def draw(camera: Camera, position: Sequence[float], attitude: Sequence[float],
         edges: Optional[Sequence[Sequence[Tuple[float, float]]]], actors: Sequence[AgentBox]) -> np.ndarray:
    """What `camera` shows of a flat world, as an RGB image, from a vehicle with this pose:
    `position` x, y, z and `attitude` as a quaternion x, y, z, w. Without `edges` there is no road."""
    vehicle = rotation(*attitude)
    turn, eye = vehicle @ rotation(*camera.rotation), vehicle @ np.array(camera.position) + np.array(position)

    def see(points) -> np.ndarray:                          # world -> camera axes
        return (np.asarray(points, float) - eye) @ turn

    def fill(corners: np.ndarray, colour):
        pixels = np.stack([camera.fx * corners[:, 0] / corners[:, 2] + camera.cx,
                           camera.fy * corners[:, 1] / corners[:, 2] + camera.cy], 1)
        hull = cv2.convexHull(np.clip(pixels, -8000, 8000).astype(np.float32))
        cv2.fillConvexPoly(image, np.round(hull * 16).astype(np.int32), colour, cv2.LINE_8, 4)

    image = np.empty((camera.height, camera.width, 3), np.uint8)
    image[:] = SKY
    image[int(round(camera.cy)):] = GROUND                  # the camera looks along the horizon
    lines = [np.asarray(line, float) for line in edges or ()]
    if len(lines) == 2 and len(lines[0]) == len(lines[1]):
        _strip(see(_on_ground(lines[0])), see(_on_ground(lines[1])), ROAD, fill)
    for line in lines:
        along = np.gradient(line, axis=0)
        aside = np.stack([-along[:, 1], along[:, 0]], 1) / np.linalg.norm(along, axis=1, keepdims=True)
        _strip(see(_on_ground(line + aside * LINE_M / 2)), see(_on_ground(line - aside * LINE_M / 2)), EDGE, fill)
    shapes = []
    for a in actors:
        c, s = math.cos(a.yaw), math.sin(a.yaw)
        height = HEIGHT_M.get(a.label, CAR_HEIGHT_M)
        corners = see([(a.x + c * l - s * w, a.y + s * l + c * w, z) for l in (-a.length / 2, a.length / 2)
                       for w in (-a.width / 2, a.width / 2) for z in (0.0, height)])
        if NEAR_M < corners[:, 2].min() and corners[:, 2].min() < FAR_M:
            shapes.append((corners[:, 2].mean(), corners))
    for _, corners in sorted(shapes, key=lambda shape: -shape[0]):      # the closest one last
        fill(corners, ACTOR)
    return image


def _on_ground(line: np.ndarray) -> np.ndarray:
    return np.column_stack([line, np.zeros(len(line))])


def _strip(left: np.ndarray, right: np.ndarray, colour, fill):
    """The area between two lines with as many points each, piece by piece."""
    seen = (np.minimum(left[:, 2], right[:, 2]) > NEAR_M) & (np.minimum(left[:, 2], right[:, 2]) < FAR_M)
    for i in np.flatnonzero(seen[:-1] & seen[1:]):
        fill(np.stack([left[i], left[i + 1], right[i + 1], right[i]]), colour)


class ImageFollower(Policy):
    """Keeps its distance to the right edge line and stops for red shapes, all read from one image.

    It only understands images of draw(). It exists because a policy that sees nothing cannot
    drive through a bend: when this one does, images reach a policy at the right time and in the
    right colours, and show the road from where the vehicle is."""
    name = "image_follower"
    needs_sensors = True
    FROM_EDGE_M = 2.5               # lane middle to edge line, as in synthetic.py
    ROWS_M = tuple(range(4, 31, 2))     # where it looks for the line, in metres ahead of the camera

    def plan(self, obs):
        if obs.sensors is None or not obs.cameras:
            raise ValueError("image_follower needs a camera and its calibration")
        camera = next(iter(obs.cameras.values()))
        found = obs.sensors.frames(camera.name, [obs.t0_us])
        if len(found) == 0:
            raise ValueError(f"no image of {camera.name} at {obs.t0_us}")
        image = np.asarray(found[-1]).astype(int)
        path = self._lane(image, camera)
        gap = self._gap(image, camera, path)
        e = obs.ego_state
        speed = math.hypot(e.vx, e.vy)
        front = obs.ego_center + obs.ego_length / 2
        # A gap measured once has no speed: a standing obstacle is the safe assumption.
        return follow_path(path, speed, obs.n_steps, obs.dt_s, max(speed, 8.0),
                           lambda t, along, going: None if gap is None else (gap - front - along, 0.0))

    def _lane(self, image: np.ndarray, camera: Camera) -> List[Tuple[float, float]]:
        """The middle of the lane in the vehicle frame, from the right edge line. The line is the
        last white in a row that has road to its left."""
        white = (image > 225).all(2)
        edge = []
        for ahead in self.ROWS_M:
            row = int(round(camera.cy + camera.fy * camera.position[2] / ahead))
            columns = np.flatnonzero(white[row]) if row < camera.height else ()
            groups = np.split(columns, np.flatnonzero(np.diff(columns) > 2) + 1) if len(columns) else []
            grey = np.abs(image[row] - np.array(ROAD)).max(1) < 25 if row < camera.height else None
            groups = [g for g in groups if g[0] >= 4 and grey[g[0] - 4:g[0]].any()]
            if groups:
                aside = -(groups[-1].mean() - camera.cx) * ahead / camera.fx
                edge.append((ahead + camera.position[0], aside + camera.position[1]))
        if len(edge) < 3:
            raise ValueError("no edge line in the image")
        points = np.array(edge)
        along = np.gradient(points, axis=0)
        aside = np.stack([-along[:, 1], along[:, 0]], 1) / np.linalg.norm(along, axis=1, keepdims=True)
        return [(0.0, 0.0), *map(tuple, points + self.FROM_EDGE_M * aside)]

    def _gap(self, image: np.ndarray, camera: Camera, path: List[Tuple[float, float]]) -> Optional[float]:
        """How far ahead of the rear axle the closest red shape in the lane begins."""
        red = (image[..., 0] > 150) & (image[..., 1] < 90) & (image[..., 2] < 90)
        lowest = np.where(red.any(0), camera.height - 1 - np.argmax(red[::-1], axis=0), -1)
        columns = np.flatnonzero(lowest > camera.cy + 1)
        if not len(columns):
            return None
        ahead = camera.fy * camera.position[2] / (lowest[columns] + 1 - camera.cy)
        aside = -(columns - camera.cx) * ahead / camera.fx + camera.position[1]
        x, y = np.array(path).T
        in_lane = np.abs(aside - np.interp(ahead + camera.position[0], x, y)) < 1.4
        return float((ahead + camera.position[0])[in_lane].min()) if in_lane.any() else None


# ── the renderer ─────────────────────────────────────────────────────────────────────────

def renderer(adapter):
    """Answers AlpaSim's SensorsimService with drawings of the clips of `adapter`. The road is the one
    of the clip; where everybody is, AlpaSim says with every request."""
    import provenance
    import protocol as wire
    from alpasim_scene import placement

    @lru_cache(maxsize=512)
    def scene(clip_id: str):
        sc = adapter.load(clip_id)
        if sc is None:
            raise LookupError(f"{adapter.name} has no clip {clip_id!r}")
        at = placement(sc)
        edges = [[(x - at.x, y - at.y) for x, y in line] for line in sc.road_edges or ()]
        return sc.cameras, edges, {track: boxes[-1] for track, boxes in sc.agents.items()}

    class Renderer(wire.sensors_grpc.SensorsimServiceServicer):
        def get_version(self, request, context):
            return wire.common.VersionId(version_id="stand_in", git_hash=provenance.file_hash(__file__)[:12])

        def get_available_scenes(self, request, context):
            return wire.common.AvailableScenesReturn(scene_ids=adapter.list_clips())

        def get_available_ego_masks(self, request, context):
            return wire.sensors.AvailableEgoMasksReturn()

        def get_available_cameras(self, request, context):
            return wire.sensors.AvailableCamerasReturn(
                available_cameras=[wire.camera_message(c) for c in scene(request.scene_id)[0].values()])

        def render_rgb(self, request, context):
            _, edges, boxes = scene(request.scene_id)
            # The request gives the pose of the camera, not of the vehicle that carries it.
            camera = wire.camera_of(wire.sensors.AvailableCamerasReturn.AvailableCamera(
                intrinsics=request.camera_intrinsics, rig_to_camera=wire.pose((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))))
            sx, sy = request.resolution_w / camera.width, request.resolution_h / camera.height
            camera = dataclasses.replace(camera, width=request.resolution_w, height=request.resolution_h, fx=sx * camera.fx,
                                         fy=sy * camera.fy, cx=sx * camera.cx, cy=sy * camera.cy)
            others = []
            for o in request.dynamic_objects:
                where = o.pose_pair.end_pose
                others.append(dataclasses.replace(boxes[o.track_id], x=where.vec.x, y=where.vec.y,
                                                  yaw=yaw_of(wire.attitude_of(where))))
            eye = request.sensor_pose.end_pose
            image = draw(camera, wire.position_of(eye), wire.attitude_of(eye), edges, others)
            kind = ".jpg" if request.image_format == wire.sensors.ImageFormat.JPEG else ".png"
            _, data = cv2.imencode(kind, image[:, :, ::-1])
            return wire.sensors.RGBRenderReturn(image_bytes=data.tobytes())

    return Renderer()


def main():
    from concurrent import futures

    import grpc

    import protocol as wire
    from adapters import get_adapter

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default="synthetic", help="name of an adapter whose clips have a camera")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0, help="0 takes a free one")
    ap.add_argument("--address-file", help="write host:port here once it answers")
    ap.add_argument("--parent", type=int, help="stop when the parent is no longer the process with this id")
    a = ap.parse_args()
    server = grpc.server(futures.ThreadPoolExecutor(8), options=wire.OPTIONS)
    wire.sensors_grpc.add_SensorsimServiceServicer_to_server(renderer(get_adapter(a.dataset)), server)
    address = f"{a.host}:{server.add_insecure_port(f'{a.host}:{a.port}')}"
    server.start()
    print(f"images of {a.dataset} are drawn at {address}", flush=True)
    wire.stay(server, address, a.address_file, a.parent)


if __name__ == "__main__":
    main()
