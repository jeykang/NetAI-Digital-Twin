#!/usr/bin/env python3
"""AlpaSim's messages for policies (proto/), and how they map to the types in scenario.py.

A policy server and whoever calls it use this one module, so what a policy is given is put
together and taken apart by the same rules, whether the evaluator or the simulator asks.

Frames. AlpaSim places everything in one `local` frame. Positions travel as 32-bit numbers, which
are good to a few hundredths of a millimetre near the origin and to half a metre in map
coordinates: whoever opens a session puts the origin close to the vehicle. Route, actors and
velocities are given in the frame of the vehicle at that moment (x forward, y left, z up).

Runs on Python 3.8 and later, because a policy keeps the Python version it was published with.
"""
from __future__ import annotations

import dataclasses
import glob
import hashlib
import math
import os
import shutil
import sys
import tempfile
import time
from typing import Optional, Sequence, Tuple

from scenario import Camera

HERE = os.path.dirname(os.path.abspath(__file__))
# Images and long histories are larger than gRPC's usual limit of 4 MB. A policy is on this machine or
# in the same network, so no web proxy is asked for the way.
OPTIONS = [("grpc.max_receive_message_length", 256 << 20), ("grpc.max_send_message_length", 256 << 20),
           ("grpc.enable_http_proxy", 0)]
# What the open-loop evaluator asks for with a session, and the simulator does not: how far ahead
# the plan has to reach, and how far apart its points are. Seconds, as text.
HORIZON_KEY, STEP_KEY = "x-horizon-s", "x-dt-s"
# In the debug information of an answer, which is JSON: why there is no plan (one of
# evaluator.REASONS) and the text that goes with it.
FAULT, DETAIL = "policy_fault", "detail"


def _messages():
    """The modules made from proto/: AlpaSim's own where it is installed, else ours."""
    try:
        import alpasim_grpc.v0.egodriver_pb2_grpc                   # noqa: F401
    except ImportError:
        sys.path.append(_generated())
    from alpasim_grpc.v0 import (common_pb2, egodriver_pb2, egodriver_pb2_grpc, sensorsim_pb2,
                                 sensorsim_pb2_grpc, traffic_pb2)
    return common_pb2, egodriver_pb2, egodriver_pb2_grpc, sensorsim_pb2, sensorsim_pb2_grpc, traffic_pb2


def _generated() -> str:
    """A folder with the modules for this Python and protobuf, made when it is not there yet."""
    import google.protobuf
    import grpc_tools
    from grpc_tools import protoc

    source = os.path.join(HERE, "proto")
    files = sorted(glob.glob(os.path.join(source, "alpasim_grpc", "v0", "*.proto")))
    digest = hashlib.sha256("{}.{} {}".format(*sys.version_info[:2], google.protobuf.__version__).encode())
    for name in files:
        with open(name, "rb") as fh:
            digest.update(fh.read())
    folder = os.path.join(source, ".generated", digest.hexdigest()[:16])
    if os.path.isdir(folder):
        return folder
    try:
        os.makedirs(os.path.dirname(folder), exist_ok=True)
        work = tempfile.mkdtemp(dir=os.path.dirname(folder))
    except OSError:                                                 # mounted read-only, for example
        work = folder = tempfile.mkdtemp(prefix="alpasim_grpc-")
    wrong = protoc.main(["protoc", f"-I{source}", f"-I{os.path.dirname(grpc_tools.__file__)}/_proto",
                         f"--python_out={work}", f"--grpc_python_out={work}", *files])
    if wrong:
        raise RuntimeError(f"protoc could not read {source}")
    if work != folder:
        try:
            os.rename(work, folder)
        except OSError:                                             # another process was faster
            shutil.rmtree(work)
    return folder


common, driver, driver_grpc, sensors, sensors_grpc, traffic = _messages()


def stay(server, address: str, address_file: Optional[str] = None, parent: Optional[int] = None):
    """Answer until the process `parent` is no longer the one that this one was started by, or for
    good. `address_file` gets the address, for policy_client.started to find."""
    if address_file:
        with open(address_file + ".tmp", "w") as fh:
            fh.write(address)
        os.replace(address_file + ".tmp", address_file)
    while parent is None or os.getppid() == parent:
        time.sleep(0.5)
    server.stop(0)


# ── messages ─────────────────────────────────────────────────────────────────────────────

def vector(v: Sequence[float]):
    return common.Vec3(x=v[0], y=v[1], z=v[2])


def pose(position: Sequence[float], attitude: Sequence[float]):
    x, y, z, w = attitude
    return common.Pose(vec=vector(position), quat=common.Quat(x=x, y=y, z=z, w=w))


def position_of(p) -> Tuple[float, float, float]:
    return p.vec.x, p.vec.y, p.vec.z


def attitude_of(p) -> Tuple[float, float, float, float]:
    return p.quat.x, p.quat.y, p.quat.z, p.quat.w


# Lens models by their name in scenario.Camera, with the order of `distortion` in each.
#   pinhole   k1..k6 (radial), p1, p2 (tangential), s1..s4 (thin prism), as in OpenCV
#   fisheye   k1..k4 (radial), largest angle to the optical axis in radians, as in OpenCV
#   ftheta    c1, c2, ...: what lies at an angle a to the axis is f a (1 + c1 a + c2 a^2 + ...) from the middle
def camera_message(camera: Camera):
    spec = sensors.CameraSpec(logical_id=camera.name, resolution_h=camera.height, resolution_w=camera.width,
                              shutter_type=sensors.ShutterType.GLOBAL)
    lens = {"pinhole": spec.opencv_pinhole_param, "fisheye": spec.opencv_fisheye_param,
            "ftheta": spec.ftheta_param}.get(camera.model)
    if lens is None:
        raise ValueError(f"{camera.name}: a lens of the model {camera.model!r} cannot be described to a policy yet")
    lens.principal_point_x, lens.principal_point_y = camera.cx, camera.cy
    k = camera.distortion
    if camera.model == "ftheta":
        lens.reference_poly = lens.ANGLE_TO_PIXELDIST
        lens.angle_to_pixeldist_poly.extend([0.0, camera.fy, *(camera.fy * c for c in k)])
        lens.linear_cde.linear_c = camera.fx / camera.fy
    else:
        lens.focal_length_x, lens.focal_length_y = camera.fx, camera.fy
    if camera.model == "pinhole":
        lens.radial_coeffs.extend(k[:6])
        lens.tangential_coeffs.extend(k[6:8])
        lens.thin_prism_coeffs.extend(k[8:12])
    elif camera.model == "fisheye" and k:
        lens.radial_coeffs.extend(k[:4])
        lens.max_angle = k[4] if len(k) > 4 else 0.0
    return sensors.AvailableCamerasReturn.AvailableCamera(
        logical_id=camera.name, intrinsics=spec, rig_to_camera=pose(camera.position, camera.rotation))


def _ftheta_of(message) -> Camera:
    from cameras import ftheta

    spec, lens = message.intrinsics, message.intrinsics.ftheta_param
    # Images that were scaled more in one direction than in the other have a factor for x. Skewed ones are not known here.
    wider, *skew = (lens.linear_cde.linear_c or 1.0, lens.linear_cde.linear_d, lens.linear_cde.linear_e)
    forward = lens.reference_poly != lens.PIXELDIST_TO_ANGLE
    camera = ftheta(message.logical_id, spec.resolution_w, spec.resolution_h, lens.principal_point_x, lens.principal_point_y,
                    position_of(message.rig_to_camera), attitude_of(message.rig_to_camera),
                    **{"to_pixels": [*lens.angle_to_pixeldist_poly]} if forward else {"to_angle": [*lens.pixeldist_to_angle_poly]})
    return dataclasses.replace(camera, fx=math.nan if any(skew) else wider * camera.fx)


def camera_of(message) -> Camera:
    spec = message.intrinsics
    which = spec.WhichOneof("camera_param")
    models = {"opencv_pinhole_param": "pinhole", "opencv_fisheye_param": "fisheye"}
    if which == "ftheta_param":
        return _ftheta_of(message)
    if which not in models:
        # A policy gets its image all the same; only its calibration is not known here.
        return Camera(message.logical_id, spec.resolution_w, spec.resolution_h, math.nan, math.nan, math.nan,
                      math.nan, position_of(message.rig_to_camera), attitude_of(message.rig_to_camera), which or "")
    lens = getattr(spec, which)
    if which == "opencv_pinhole_param":
        k = [*lens.radial_coeffs]
        rest = [*lens.tangential_coeffs], [*lens.thin_prism_coeffs]
        if any(map(any, rest)):
            k = (k + [0.0] * 6)[:6] + (rest[0] + [0.0] * 2)[:2] + rest[1]
    else:
        k = [*lens.radial_coeffs] + ([lens.max_angle] if lens.max_angle else [])
    return Camera(message.logical_id, spec.resolution_w, spec.resolution_h, lens.focal_length_x,
                  lens.focal_length_y, lens.principal_point_x, lens.principal_point_y,
                  position_of(message.rig_to_camera), attitude_of(message.rig_to_camera), models[which], tuple(k))
