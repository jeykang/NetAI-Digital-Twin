"""Write the common Bronze tables of a dataset as files, from what its adapter hands out.

NVIDIA's dataset gets its tables from its own files (canonical_bronze.py). Any other dataset with an
adapter (evaluation/adapters.py) gets the same tables, with the same columns, in two steps: this
program runs on the host, where the adapter can read the dataset, and load_common_tables.py lands its
files from the Spark container, which has neither the adapters nor pyarrow. Silver and Gold are then
built from the tables and know no dataset.

    python -m nvidia_ingestion.common_tables --dataset synthetic --root /data/synthetic     # host
    python -m nvidia_ingestion.pipeline --bronze --dataset synthetic --root /data/synthetic # container

Output, below <root>/.tables:
    Session, Clip                   a row per drive; one per clip, with date, hour, place and country
    EgoMotion, Frame                a row per pose; one per moment at which anything was recorded
    Calibration                     the size of the vehicle, and each camera's lens and place on it
    Camera                          a row per picture. The adapter does not say in which file it is
    DynamicObject                   a row per box of a road user, as seen from the vehicle
    tables.json                     what was written; it is there once everything else is

A table without a row has no file: a dataset without cameras gets no Camera table. Lidar and radar
sweeps are not listed, because an adapter hands out the points but not the times of the sweeps. A clip
that cannot be loaded has a row in Clip and no other. It is named, and Silver leaves it out. A clip that
the adapter says was withdrawn has no row at all.
"""
import functools
import glob
import hashlib
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from nvidia_ingestion.config import NVIDIA  # noqa: E402
from planning import signals  # noqa: E402

# As canonical_bronze.py builds them
TABLES = {
    "Session": {"session_id": "string", "session_name": "string", "clip_id_list": "string"},
    "Clip": {"clip_id": "string", "session_id": "string", "clip_idx": "int32", "frame_id_list": "string",
             "date": "string", "city": "string", "site": "string", "country": "string", "hour_of_day": "int32"},
    "Calibration": {"clip_id": "string", "sensor_name": "string", "extrinsics": "string", "camera_intrinsics": "string"},
    "Camera": {"clip_id": "string", "frame_id": "string", "system_timestamp": "int64", "sensor_timestamp": "int64",
               "camera_name": "string", "filename": "string"},
    "EgoMotion": {"session_id": "string", "clip_id": "string", "frame_id": "string", "translation": "string",
                  "rotation": "string"},
    "Frame": {"frame_id": "string", "clip_id": "string", "episode_id": "string", "frame_idx": "int32",
              "sensor_timestamps": "string"},
    "DynamicObject": {"clip_id": "string", "frame_id": "string", "boxes_3d": "string", "category": "string"},
}
FOLDER, DONE = ".tables", "tables.json"
BATCH = 200                     # clips in one file of a table
LOOK_US = 10_000                # a reader is asked for its latest picture this often: 100 a second can be told apart


def _json(value):
    return json.dumps(value, separators=(",", ":"))


def _when(recorded_at):
    """(date, hour) of ClipInfo.recorded_at, each None if it is not in there."""
    if not recorded_at:
        return None, None
    found = re.fullmatch(r"(\d{4}-(?:0\d|1[0-2])-[0-3]\d)(?:[T ]([01]\d|2[0-3])\b.*)?", recorded_at)
    if not found:
        raise ValueError(f"recorded_at is {recorded_at!r}, which is not a time in ISO 8601")
    return found.group(1), None if found.group(2) is None else int(found.group(2))


def _rotation(pose):
    """Of a pose as a quaternion. An adapter that knows no more than the heading leaves the quaternion as it is."""
    q = (pose.qx, pose.qy, pose.qz, pose.qw)
    return (0.0, 0.0, math.sin(pose.yaw / 2), math.cos(pose.yaw / 2)) if q == (0.0, 0.0, 0.0, 1.0) else q


def _pictures(sc):
    """(camera, time) of every picture of a clip."""
    span = sc.sensor_span_us() if sc.sensor_factory is not None else None
    if span is None:
        return
    first, last = span
    reader = sc.sensor_factory(sc.clip_id, last)
    if reader is None:
        return
    for camera in sc.cameras or reader.available():
        times = set()
        for t_us in (*range(first, last, LOOK_US), last):
            try:
                times.update(reader.frame_times(camera, [t_us]))
            except (KeyError, ValueError):          # this one starts later, ends earlier, or is not there
                continue
        yield from ((camera, t_us) for t_us in sorted(times))


def rows_of(sc, session_id):
    """{table: rows} for one clip."""
    clip_id = sc.clip_id

    def frame(t_us):                                # as canonical_bronze._frame_id
        return hashlib.sha256(f"{clip_id}:{t_us}".encode()).hexdigest()[:16]

    size = {"length": sc.ego_length, "width": sc.ego_width, "rear_axle_to_bbox_center": sc.ego_center}
    calibration = [{"clip_id": clip_id, "sensor_name": "vehicle", "extrinsics": _json(size)}]
    for name, camera in sc.cameras.items():
        calibration.append({
            "clip_id": clip_id, "sensor_name": name,
            "extrinsics": _json(dict(zip(("qx", "qy", "qz", "qw", "x", "y", "z"), (*camera.rotation, *camera.position)))),
            "camera_intrinsics": _json({key: getattr(camera, key) for key in (
                "width", "height", "cx", "cy", "fx", "fy", "model", "distortion")})})
    ego = [{"session_id": session_id, "clip_id": clip_id, "frame_id": frame(e.t_us),
            "translation": _json({"x": e.x, "y": e.y, "z": e.z}),
            "rotation": _json(dict(zip(("qx", "qy", "qz", "qw"), _rotation(e))))} for e in sc.ego]
    objects = []
    for boxes in sc.agents.values():
        for b in boxes:
            e = sc.ego_at(b.t_us)
            x, y = signals.from_vehicle(e, b.x, b.y)
            turn = (b.yaw - e.yaw) / 2
            objects.append({"clip_id": clip_id, "frame_id": frame(b.t_us), "category": b.label, "boxes_3d": _json(
                [x, y, None, b.length, b.width, None, 0.0, 0.0, math.sin(turn), math.cos(turn)])})
    pictures = list(_pictures(sc))
    times = {e.t_us for e in sc.ego} | {b.t_us for boxes in sc.agents.values() for b in boxes} | {t for _, t in pictures}
    return {"Calibration": calibration, "EgoMotion": ego, "DynamicObject": objects,
            "Camera": [{"clip_id": clip_id, "frame_id": frame(t), "system_timestamp": t, "sensor_timestamp": t,
                        "camera_name": camera} for camera, t in pictures],
            "Frame": [{"frame_id": frame(t), "clip_id": clip_id, "frame_idx": i, "sensor_timestamps": _json([t])}
                      for i, t in enumerate(sorted(times), 1)]}


def _write(folder, table, name, rows):
    import pyarrow as pa

    schema = pa.schema([(column, getattr(pa, kind)()) for column, kind in TABLES[table].items()])
    signals.write_rows(os.path.join(folder, table, name), rows, schema)


_opened = functools.lru_cache(maxsize=1)(signals.open_dataset)      # once per process: some read an index first


def write_batch(dataset, root, first, clips):
    """Write the tables of some clips, given as (clip id, session id). Returns ({table: rows}, {clip: why it could not
    be loaded})."""
    adapter = _opened(dataset, root)
    tables, missing = {}, {}
    for clip_id, session_id in clips:
        try:
            sc = adapter.load(clip_id)
            if sc is None:
                raise LookupError("the dataset has no ego motion for it")
            found = rows_of(sc, session_id)
        except Exception as error:
            missing[clip_id] = str(error) or type(error).__name__
            continue
        for table, rows in found.items():
            tables.setdefault(table, []).extend(rows)
    for table, rows in tables.items():
        if rows:
            _write(os.path.join(root, FOLDER), table, f"clips_{first:06d}.parquet", rows)
    return {table: len(rows) for table, rows in tables.items()}, missing


def _clear(folder):
    """Take away what an earlier run wrote, first the file that says it is complete."""
    for path in (os.path.join(folder, DONE), *(p for table in TABLES for p in glob.glob(
            os.path.join(glob.escape(folder), table, "*.parquet*")))):
        if os.path.exists(path):
            os.remove(path)


def run(dataset, root=None, workers=1):
    """Write all tables. Returns what tables.json holds."""
    if dataset in NVIDIA:
        raise SystemExit("NVIDIA's dataset has a loader of its own: python -m nvidia_ingestion.pipeline --bronze")
    adapter = signals.open_dataset(dataset, root)
    root, folder, start = adapter.root, os.path.join(adapter.root, FOLDER), time.time()
    clips = sorted(set(adapter.list_clips()) - signals.withdrawn(adapter))
    if not clips:
        raise SystemExit(f"{dataset} has no clips in {root}: nothing was written")
    drives, rows = {}, []
    for clip_id in clips:
        info = adapter.clip_info(clip_id)
        try:
            date, hour = _when(info.recorded_at)
        except ValueError as error:
            raise SystemExit(f"{clip_id}: {error}. Nothing was written") from error
        drive = drives.setdefault(info.drive_id or clip_id, [])
        drive.append(clip_id)
        rows.append({"clip_id": clip_id, "session_id": info.drive_id or clip_id, "clip_idx": len(drive), "date": date,
                     "city": info.place, "country": info.country, "hour_of_day": hour})
    _clear(folder)
    batches = [(first, [(row["clip_id"], row["session_id"]) for row in rows[first:first + BATCH]])
               for first in range(0, len(rows), BATCH)]
    tables, missing = {"Session": len(drives), "Clip": len(rows)}, {}
    with ProcessPoolExecutor(max_workers=workers) if workers > 1 else _Here() as pool:
        for n, (written, not_loaded) in enumerate(pool.map(
                write_batch, *zip(*((dataset, root, first, some) for first, some in batches))), 1):
            missing.update(not_loaded)
            for table, count in written.items():
                tables[table] = tables.get(table, 0) + count
            print(f"[tables] {min(n * BATCH, len(rows)):,} of {len(rows):,} clips ({time.time() - start:.0f} s)", flush=True)
    if len(missing) == len(rows):
        raise SystemExit(f"none of the {len(rows)} clips could be loaded, for example {next(iter(missing.items()))}")
    _write(folder, "Session", "all.parquet", [
        {"session_id": drive, "session_name": drive, "clip_id_list": _json(some)} for drive, some in drives.items()])
    _write(folder, "Clip", "all.parquet", rows)
    about = {"dataset": dataset, "written_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "tables": {table: tables.get(table, 0) for table in TABLES}, "not_loaded": missing}
    path = os.path.join(folder, DONE)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(about, fh, indent=1)
    os.replace(path + ".tmp", path)
    for clip_id, why in list(missing.items())[:20]:
        print(f"  [WARN] {clip_id}: {why}", flush=True)
    print(f"[tables] wrote {', '.join(f'{table} {count:,}' for table, count in about['tables'].items())} rows to {folder}. "
          f"{len(missing):,} of {len(rows):,} clips could not be loaded", flush=True)
    return about


class _Here:
    """In place of a pool: one batch after the other, in this process."""
    map = staticmethod(map)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def main(argv=None):
    parser = signals.arguments(__doc__)
    parser.add_argument("--workers", type=int, default=1, help=f"processes that load {BATCH} clips each at a time (default: 1)")
    options = parser.parse_args(argv)
    run(options.dataset, options.root, options.workers)


if __name__ == "__main__":
    main()
