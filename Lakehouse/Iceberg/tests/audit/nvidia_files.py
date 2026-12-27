"""Writes clips as files in NVIDIA's layout, for tests of what reads that dataset.

They have the traits of the real files that have caused trouble: ego motion at 100 Hz that goes on for two minutes
after the labels, a road that climbs, boxes in the frame of the vehicle and at times of their own, tracks that begin
and end somewhere in the clip, and a clock that starts at zero."""
import io
import math
import os
import zipfile

SLOPE = 0.05                    # five metres up in a hundred
LATER_US = 3_700                # from a pose of the vehicle to the boxes that were seen from it
ONWARD_S = 120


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
