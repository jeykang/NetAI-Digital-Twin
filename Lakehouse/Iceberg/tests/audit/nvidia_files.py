"""Writes clips as files in NVIDIA's layout, for tests of what reads that dataset.

They have the traits of the real files that have caused trouble: ego motion at 100 Hz that goes on for two minutes
after the labels, a road that climbs, boxes in the frame of the vehicle and at times of their own, tracks that begin
and end somewhere in the clip, and a clock that starts at zero."""
import dataclasses
import io
import math
import os
import zipfile

SLOPE = 0.05                    # five metres up in a hundred
LATER_US = 3_700                # from a pose of the vehicle to the boxes that were seen from it
ONWARD_S = 120
LIDAR = "lidar_top_360fov"
# How it is mounted: a quarter turned and leaning a little, 1.9 m above the road
MOUNT = {"sensor_name": LIDAR, "qx": 0.0123407, "qy": 0.0123407, "qz": 0.7069991, "qw": 0.7069991, "x": 1.2, "y": 0.1, "z": 1.9}


def _ego_motion(sc):
    """[(t_us, x, y, yaw, vx, vy, ax, ay)] of the clip, and then straight on. Acceleration in the frame of the vehicle."""
    rows = []
    for a, b in zip(sc.ego, sc.ego[1:]):
        steps, turn = round((b.t_us - a.t_us) / 10_000), math.remainder(b.yaw - a.yaw, 2 * math.pi)
        for k in range(steps):
            f = k / steps
            rows.append((a.t_us + k * 10_000, a.x + f * (b.x - a.x), a.y + f * (b.y - a.y), a.yaw + f * turn,
                         a.vx + f * (b.vx - a.vx), a.vy + f * (b.vy - a.vy), a.ax, a.ay))
    e, speed = sc.ego[-1], max(3.0, math.hypot(sc.ego[-1].vx, sc.ego[-1].vy))
    c, s = math.cos(e.yaw), math.sin(e.yaw)
    rows.append((e.t_us, e.x, e.y, e.yaw, e.vx, e.vy, e.ax, e.ay))
    for k in range(1, ONWARD_S * 100):
        rows.append((e.t_us + k * 10_000, e.x + c * speed * k / 100, e.y + s * speed * k / 100, e.yaw, c * speed, s * speed, 0.0, 0.0))
    return rows


def june(adapter, wrong=("velocity", "acceleration")):
    """NVIDIA's adapter with its conversions as they were until 57098d6. The dataset records velocity and acceleration in
    the world frame."""
    class June(adapter):
        def _ego(self, clip_id):
            out = []
            for e in super()._ego(clip_id):
                c, s = math.cos(e.yaw), math.sin(e.yaw)
                if "velocity" in wrong:             # turned as if it were in the vehicle's frame
                    e = dataclasses.replace(e, vx=c * e.vx - s * e.vy, vy=s * e.vx + c * e.vy)
                if "acceleration" in wrong:         # not turned at all
                    e = dataclasses.replace(e, ax=c * e.ax - s * e.ay, ay=s * e.ax + c * e.ay)
                out.append(e)
            return out
    return June


def write_lidar(root, clips):
    """Sweeps of the clips, five a second, as Draco clouds in the frame of the sensor, and how it is mounted."""
    import DracoPy
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq
    from frames import Frame

    from .recording import cloud

    folders = [os.path.join(root, *part.split("/")) for part in (f"lidar/{LIDAR}/{LIDAR}.chunk_0001", "calibration/sensor_extrinsics")]
    for folder in folders:
        os.makedirs(folder)
    sensor = Frame([MOUNT[k] for k in "xyz"], [MOUNT[k] for k in ("qx", "qy", "qz", "qw")])
    for clip, sc in clips.items():
        rows = []
        for i in range(2, len(sc.ego), 2):
            e, boxes = sc.ego[i], []
            for b in (b for track in sc.agents.values() for b in track if b.t_us == e.t_us):
                c, s, dx, dy = math.cos(e.yaw), math.sin(e.yaw), b.x - e.x, b.y - e.y
                if math.hypot(dx, dy) < 35.0:
                    boxes.append((c * dx + s * dy, c * dy - s * dx, b.yaw - e.yaw, b.length, b.width, 1.5))
            points = sensor.into(cloud(boxes, (360, 24))).astype(np.float32)
            rows.append({"spin_start_timestamp": e.t_us - sc.ego[0].t_us - 100_000, "spin_end_timestamp": e.t_us - sc.ego[0].t_us,
                         "draco_encoded_pointcloud": DracoPy.encode(points, quantization_bits=16)})
        pq.write_table(pa.Table.from_pylist(rows), os.path.join(folders[0], f"{clip}.{LIDAR}.parquet"))
    pq.write_table(pa.Table.from_pylist([{"clip_id": clip, **MOUNT} for clip in clips]),
                   os.path.join(folders[1], "sensor_extrinsics.chunk_0001.parquet"))


def write_calibration(root, clips, cameras, lens=lambda clip, camera, row: row, place=lambda clip, camera, row: row):
    """The lenses and places of {name: Camera} on the vehicles of all clips. `lens` and `place` may change a row, or leave it out with None."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    lenses, places = [], []
    for clip in clips:
        for name, c in cameras.items():
            row = {"clip_id": clip, "camera_name": name, "width": float(c.width), "height": float(c.height), "cx": c.cx, "cy": c.cy,
                   **{f"fw_poly_{n}": v for n, v in enumerate([0.0, c.fx, *(c.fx * k for k in c.distortion[:3])])}}
            lenses.append(lens(clip, name, row))
            row = {"clip_id": clip, "sensor_name": name, **dict(zip(("qx", "qy", "qz", "qw"), c.rotation)), **dict(zip("xyz", c.position))}
            places.append(place(clip, name, row))
    for what, rows in (("camera_intrinsics", lenses), ("sensor_extrinsics", places)):
        folder = os.path.join(root, "calibration", what)
        os.makedirs(folder, exist_ok=True)
        rows = [r for r in rows if r]
        columns = {k: [r.get(k) for r in rows] for k in sorted({k for r in rows for k in r})}
        pq.write_table(pa.table(columns), os.path.join(folder, f"{what}.chunk_0001.parquet"))


def write_video(root, clip, sc, camera, every=2):
    """What this camera of the vehicle sees, as a video of drawn images: one for every second pose."""
    import cv2
    import pyarrow as pa
    import pyarrow.parquet as pq
    import stand_in
    from frames import heading

    folder = os.path.join(root, "camera", camera.name, f"{camera.name}.chunk_0001")
    os.makedirs(folder, exist_ok=True)
    path, seen = os.path.join(folder, f"{clip}.{camera.name}"), sc.ego[::every]
    video = cv2.VideoWriter(path + ".mp4", cv2.VideoWriter_fourcc(*"mp4v"), 10 / every, (camera.width, camera.height))
    for e in seen:
        boxes = [b for track in sc.agents.values() for b in track if b.t_us == e.t_us]
        video.write(stand_in.draw(camera, (e.x, e.y, 0.0), heading(e.yaw), sc.road_edges, boxes)[:, :, ::-1])
    video.release()
    pq.write_table(pa.table({"timestamp": [e.t_us - sc.ego[0].t_us for e in seen], "frame_index": list(range(len(seen)))}), path + ".timestamps.parquet")


def write(root, clips):
    """Write {clip_id: Scenario} below `root`. Returns {clip_id: {track_id in the files: track in the scenario}}."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    folders = [os.path.join(root, *part.split("/")) for part in (
        "labels/egomotion/egomotion.chunk_0001", "labels/obstacle.offline", "calibration/vehicle_dimensions")]
    for folder in folders:
        os.makedirs(folder)
    names, sizes = {}, []
    with zipfile.ZipFile(os.path.join(folders[1], "obstacle.offline.chunk_0001.zip"), "w") as archive:
        for clip, sc in clips.items():
            first, up = sc.ego[0], -math.atan(SLOPE) / 2
            poses = []
            for t, x, y, yaw, vx, vy, ax, ay in _ego_motion(sc):
                c, s, half = math.cos(yaw), math.sin(yaw), yaw / 2
                poses.append({"timestamp": t - first.t_us, "x": x, "y": y, "z": SLOPE * math.dist((x, y), (first.x, first.y)),
                              "qx": -math.sin(half) * math.sin(up), "qy": math.cos(half) * math.sin(up),
                              "qz": math.sin(half) * math.cos(up), "qw": math.cos(half) * math.cos(up),
                              "vx": vx, "vy": vy, "vz": 0.0, "ax": c * ax - s * ay, "ay": s * ax + c * ay, "az": 0.0})
            pq.write_table(pa.Table.from_pylist(poses), os.path.join(folders[0], f"{clip}.egomotion.parquet"))
            at, boxes = {e.t_us: e for e in sc.ego}, []
            names[clip] = {str(i): track for i, track in enumerate(sorted(sc.agents), start=1)}
            for i, track in names[clip].items():
                seen = sc.agents[track]
                for b in seen[7 * int(i) % 20: len(seen) - 11 * int(i) % 30]:
                    e = at[b.t_us]
                    c, s, dx, dy, half = math.cos(e.yaw), math.sin(e.yaw), b.x - e.x, b.y - e.y, (b.yaw - e.yaw) / 2
                    boxes.append({"timestamp_us": b.t_us - first.t_us + LATER_US, "reference_frame_timestamp_us": b.t_us - first.t_us,
                                  "track_id": int(i), "label_class": b.label, "center_x": c * dx + s * dy, "center_y": c * dy - s * dx,
                                  "center_z": 0.8, "size_x": b.length, "size_y": b.width, "size_z": 1.6, "orientation_x": 0.0,
                                  "orientation_y": 0.0, "orientation_z": math.sin(half), "orientation_w": math.cos(half)})
            packed = io.BytesIO()
            pq.write_table(pa.Table.from_pylist(boxes), packed)
            archive.writestr(f"{clip}.obstacle.offline.parquet", packed.getvalue())
            sizes.append({"clip_id": clip, "length": sc.ego_length, "width": sc.ego_width, "rear_axle_to_bbox_center": sc.ego_center})
    pq.write_table(pa.Table.from_pylist(sizes), os.path.join(folders[2], "vehicle_dimensions.chunk_0001.parquet"))
    return names
