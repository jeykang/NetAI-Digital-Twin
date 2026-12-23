"""Measure how dark each on-disk clip is, from its front-wide camera footage.

`hour_of_day` is not a reliable darkness signal (see `daylight.py`), so the Gold
scorer prefers a measurement. For every clip this reads a few frames of
`camera/camera_front_wide_120fov/<chunk>/<clip>.camera_front_wide_120fov.mp4`
and stores the sky value of each (`daylight.sky_value`): the median over the
frames is the clip's value.

Output: `<root>/.sky/sky_brightness.parquet`
    clip_id      string
    sky_value    double   median over the sampled frames, 0-255
    sky_min      double
    sky_max      double
    n_frames     int32    frames that could be decoded (0 = unreadable, value NULL)
    measured_at  string

The file is rewritten atomically at every checkpoint, and clips already in it are
skipped on the next run. With --force every clip is measured again: a stored row stays
until its new value exists, so --limit, an interrupted run or a video that cannot be
read this time takes no value away. `edge_case_scorer` reads the file on the next Gold
scoring run and `evaluation/episodes.py` uses it for condition labels.

CPU only, no Spark. Needs opencv, numpy and pyarrow (the venv used for
`cosmos_augmentation` has them):

    python -m nvidia_ingestion.sky_brightness_runner
    python -m nvidia_ingestion.sky_brightness_runner --root /path/to/subset --workers 16
"""
from __future__ import annotations

import argparse
import os
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional

from .daylight import sky_value
from .withdrawn import withdrawn_clip_ids

CAMERA = "camera_front_wide_120fov"
OUT_DIR = ".sky"
OUT_NAME = "sky_brightness.parquet"
MP4_PATTERN = re.compile(r"([0-9a-f-]{36})\." + CAMERA + r"\.mp4$")


def out_path(root: str) -> str:
    return os.path.join(root, OUT_DIR, OUT_NAME)


def index_videos(root: str) -> Dict[str, str]:
    """{clip_id: mp4 path} for every front-wide video under `root`."""
    camera_root = os.path.join(root, "camera", CAMERA)
    index: Dict[str, str] = {}
    if not os.path.isdir(camera_root):
        return index
    for chunk in sorted(os.listdir(camera_root)):
        chunk_dir = os.path.join(camera_root, chunk)
        if not os.path.isdir(chunk_dir):
            continue
        for name in os.listdir(chunk_dir):
            m = MP4_PATTERN.match(name)
            if m:
                index[m.group(1)] = os.path.join(chunk_dir, name)
    return index


def frame_sky_values(path: str, n_frames: int = 3) -> List[float]:
    """Sky values of `n_frames` frames spread over the video; the first frame is
    always one of them. Frames that cannot be decoded are left out."""
    import cv2

    values: List[float] = []
    cap = cv2.VideoCapture(path)
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if n_frames <= 1 or total <= 1:
            positions = [0]
        else:
            # stop short of the last frame: some encoders report one frame too many
            last = max(0, total - 2)
            positions = sorted({round(k * last / (n_frames - 1)) for k in range(n_frames)})
        for pos in positions:
            if pos:
                cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
            ok, frame = cap.read()
            value = sky_value(frame) if ok else None
            if value is not None:
                values.append(value)
    finally:
        cap.release()
    return values


def measure_clip(clip_id: str, path: str, n_frames: int = 3) -> dict:
    try:
        values = frame_sky_values(path, n_frames)
    except Exception:
        values = []
    return {
        "clip_id": clip_id,
        "sky_value": float(statistics.median(values)) if values else None,
        "sky_min": float(min(values)) if values else None,
        "sky_max": float(max(values)) if values else None,
        "n_frames": len(values),
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def _schema():
    import pyarrow as pa

    return pa.schema([
        ("clip_id", pa.string()),
        ("sky_value", pa.float64()),
        ("sky_min", pa.float64()),
        ("sky_max", pa.float64()),
        ("n_frames", pa.int32()),
        ("measured_at", pa.string()),
    ])


def read_existing(path: str) -> Dict[str, dict]:
    import pyarrow.parquet as pq

    if not os.path.isfile(path):
        return {}
    return {r["clip_id"]: r for r in pq.read_table(path).to_pylist()}


def write_rows(path: str, rows: List[dict]) -> None:
    """Write all rows with a fixed schema, replacing the file atomically."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    try:
        pq.write_table(pa.Table.from_pylist(rows, schema=_schema()), tmp)
        os.replace(tmp, path)
    except BaseException:          # a full disk, for one: the old file stays as it is
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def run(root: str, workers: int = 8, n_frames: int = 3, limit: int = 0,
        force: bool = False, checkpoint_every: int = 2000,
        only: Optional[set] = None) -> Dict[str, dict]:
    # measure_clip() counts a clip that raises as unreadable, so without OpenCV every
    # clip would look unreadable: check once, before anything is measured
    try:
        import cv2  # noqa: F401
        import pyarrow.parquet  # noqa: F401
    except ImportError as e:
        raise SystemExit(f"cannot start: {e}. The videos are read with OpenCV (cv2) and the "
                         "values stored with pyarrow; the venv used for cosmos_augmentation "
                         "has both. Nothing was measured or written.") from e
    videos = index_videos(root)
    if not videos:
        raise SystemExit(f"no {CAMERA} videos under {os.path.join(root, 'camera', CAMERA)}")
    # clips withdrawn upstream or missing from the local index are not read, and a
    # value measured for one before it was withdrawn is not kept
    blocked = withdrawn_clip_ids(root)
    skipped = sorted(c for c in videos if c in blocked)
    if skipped:
        print(f"[sky] skipping {len(skipped):,} clip(s) that were withdrawn upstream or are "
              "not in the local clip index", flush=True)
        for c in skipped:
            del videos[c]
    path = out_path(root)
    try:
        done = read_existing(path)
    except Exception as e:
        raise SystemExit(f"cannot read the stored values in {path} ({type(e).__name__}: {e}). "
                         "Nothing was measured or written; move the file away to measure "
                         "every clip from scratch.") from e
    done = {c: row for c, row in done.items() if c not in blocked}
    # an unreadable video is retried on the next run
    todo = sorted(c for c in videos
                  if (only is None or c in only)
                  and (force or c not in done or not done[c].get("n_frames")))
    if limit > 0:
        todo = todo[:limit]
    print(f"[sky] {len(videos):,} videos, {len(done):,} already measured, "
          f"{len(todo):,} to do ({n_frames} frames each, {workers} workers)", flush=True)

    t0 = time.time()
    measured = 0
    kept: List[str] = []           # not readable now, but measured by an earlier run
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for k, row in enumerate(
                pool.map(lambda c: measure_clip(c, videos[c], n_frames), todo), 1):
            clip = row["clip_id"]
            if not row["n_frames"] and done.get(clip, {}).get("n_frames"):
                kept.append(clip)
            else:
                done[clip] = row
                measured += bool(row["n_frames"])
            if k % checkpoint_every == 0:
                write_rows(path, list(done.values()))
                rate = k / max(1e-9, time.time() - t0)
                print(f"[sky] {k:,}/{len(todo):,} ({rate:.1f} clips/s)", flush=True)
    unreadable = sum(1 for r in done.values() if not r.get("n_frames"))
    # A few broken videos are normal and only counted. If this run could read none, not
    # even one that was readable before, the fault is not in the videos.
    if todo and not measured and (kept or unreadable == len(done)):
        raise SystemExit(f"none of the {len(todo):,} videos could be decoded, so no value was "
                         f"replaced. Check that this OpenCV reads MP4 files and that the videos "
                         f"under {os.path.join(root, 'camera', CAMERA)} are complete.")
    write_rows(path, list(done.values()))
    print(f"[sky] wrote {len(done):,} clips to {path} ({unreadable:,} unreadable)", flush=True)
    if kept:
        print(f"[sky] {len(kept):,} clip(s) could not be read this time and keep the value of "
              f"an earlier run: {', '.join(kept[:5])}{', ...' if len(kept) > 5 else ''}", flush=True)
    return done


def main() -> None:
    from .config import NvidiaPipelineConfig

    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--root", default=None,
                   help="dataset root (default: NVIDIA_SOURCE_PATH / the configured source)")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--frames", type=int, default=3, help="frames sampled per clip")
    p.add_argument("--limit", type=int, default=0, help="measure at most N clips (0 = all)")
    p.add_argument("--force", action="store_true",
                   help="measure every clip again; a stored value is replaced once the new one exists")
    a = p.parse_args()
    root = a.root or NvidiaPipelineConfig().nvidia.source_path
    run(root, workers=a.workers, n_frames=a.frames, limit=a.limit, force=a.force)


if __name__ == "__main__":
    main()
