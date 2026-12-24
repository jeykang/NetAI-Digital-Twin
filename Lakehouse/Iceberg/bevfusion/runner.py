"""BEVFusion multimodal perception scorer for PhysicalAI clips.

Runs in the bevfusion-runner container. Reads a CSV of clip_ids to score
(produced by a Spark query in spark-iceberg), opens the corresponding
camera mp4s + lidar parquets on NFS, samples N frames per clip, runs
BEVFusion inference, and writes per-clip difficulty scores to a parquet
in --output-dir. Gold reads <NFS>/.perception/ (the default); run_cascade.sh
writes to <NFS>/.perception_bevfusion/, from where the shards are copied.

The "difficulty score" is a temporal-consistency signal — high jitter
in detection counts / class distribution / confidence across the sampled
frames within a clip indicates the model is uncertain, which correlates
with hard scenes. We do NOT use absolute mAP; the pretrained nuScenes
checkpoint has domain shift to PhysicalAI and absolute accuracy is
unreliable. Relative-difficulty signal is what we need for Gold subset
selection.

Output schema (per clip; SHARD_SCHEMA, the same in every shard):
  clip_id              str
  n_frames_sampled     int      # 0 = nothing could be scored; the statistics are NULL
  mean_n_detections    float
  std_n_detections     float
  mean_max_conf        float
  std_max_conf         float
  class_diversity      float    # entropy of class distribution
  driving_obj_count    float    # mean detections in {car, truck, ped, cyclist}
  perception_score     float    # composite ∈ [0, 1], higher = harder; NULL when unscored
  shard_id             int
  scored_at            str
  pairing_version      int      # PAIRING_VERSION of the run that scored the clip
  frames_per_clip      int      # its --frames-per-clip
  score_thr            float    # its --score-thr

A run adds to the shard file and never starts it over: it loads the stored rows and
replaces each one when the clip has been scored again, so an interrupted run, a
--max-clips test or a shorter clip list leaves the other rows alone. With --resume
(default) a clip is skipped when its row was made with the current pairing and the
same --frames-per-clip and --score-thr. Rows without these three columns are older
and are scored again. Scores that differ in any of the three are not comparable; the
run ends by saying how many such rows the file still holds.

Each sampled moment is one lidar spin plus, from every camera, the frame whose
timestamp (the `.timestamps.parquet` sidecar next to the video) is closest to it.
A moment for which any stream fails to decode is dropped for all of them, so the
model never sees images and a point cloud from different moments.

Clips on an exclusion list (`--exclude-list`, and any `<nfs-root>/.withdrawn/*.csv`
written by nvidia_ingestion.audit_local_copy) are never read.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import glob
import math
import os
import time
from pathlib import Path

import cv2
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

# torch / mmdet3d / BEVFusion imports are deferred to main() to keep --help fast
# (and the helpers below importable without a GPU stack).

from bevfusion_infer import CAM_ORDER, IMAGE_HW, run_frame

NFS_ROOT_DEFAULT = "/mnt/netai-e2e/nvidia-physicalai-av-subset"
PERCEPTION_DIR = ".perception"
WITHDRAWN_DIR = ".withdrawn"

# Only decode the cameras BEVFusion actually consumes (CAM_ORDER, deduped).
CAMERA_SENSORS = sorted(set(CAM_ORDER))

# A camera frame further than this from the lidar spin belongs to another sweep
# (lidar runs at 10 Hz), so the moment is skipped rather than paired with it.
MAX_PAIR_GAP_US = 100_000

STAT_COLUMNS = ("mean_n_detections", "std_n_detections", "mean_max_conf",
                "std_max_conf", "class_diversity", "driving_obj_count")

# How the lidar spin and the camera frames of a moment are matched: 1 = by position in
# the files (rows without the column), 2 = by timestamp, and by position only where a
# stream has none. Raise it when the matching changes, so that clips scored the old way
# are scored again.
PAIRING_VERSION = 2

# Written explicitly: a schema inferred from the rows takes its columns from the
# first row, and a shard that started with an unscorable clip lost every
# statistics column for all its clips.
SHARD_SCHEMA = pa.schema(
    [("clip_id", pa.string()), ("n_frames_sampled", pa.int64())]
    + [(name, pa.float64()) for name in STAT_COLUMNS]
    + [("perception_score", pa.float64()), ("shard_id", pa.int64()),
       ("scored_at", pa.string()), ("pairing_version", pa.int64()),
       ("frames_per_clip", pa.int64()), ("score_thr", pa.float64())]
)


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--clip-list", required=True,
                   help="CSV/parquet with clip_id column to score")
    p.add_argument("--checkpoint", required=True,
                   help="Path to BEVFusion .pth")
    p.add_argument("--config", required=True,
                   help="Path to BEVFusion config .py")
    p.add_argument("--frames-per-clip", type=int, default=10,
                   help="Frames sampled evenly across the clip's timestamp range")
    p.add_argument("--gpu", type=int, default=0)
    p.add_argument("--shard-id", type=int, default=0)
    p.add_argument("--n-shards", type=int, default=1)
    p.add_argument("--output-dir", default=f"{NFS_ROOT_DEFAULT}/{PERCEPTION_DIR}")
    p.add_argument("--nfs-root", default=NFS_ROOT_DEFAULT)
    p.add_argument("--max-clips", type=int, default=0,
                   help="Limit for testing")
    p.add_argument("--batch-size", type=int, default=1,
                   help="Has no effect: moments are scored one at a time")
    p.add_argument("--score-thr", type=float, default=0.1,
                   help="Min box score counted as a detection. The pretrained "
                        "nuScenes checkpoint has domain shift to PhysicalAI so "
                        "absolute scores are low; tune via validate_sampling.py")
    p.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True,
                   help="Skip clips whose stored row was made with the current "
                        "camera/lidar pairing, --frames-per-clip and --score-thr "
                        "(default). --no-resume scores every listed clip again, e.g. "
                        "after a change of --config or --checkpoint; a stored row "
                        "stays until the new one exists.")
    p.add_argument("--exclude-list", action="append", default=[],
                   help="CSV with a clip_id column: clips that must not be read "
                        "(e.g. nvidia_ingestion/withdrawn_clips.csv). Repeatable; "
                        "<nfs-root>/.withdrawn/*.csv is always applied.")
    args = p.parse_args()
    if args.frames_per_clip < 1:
        p.error("--frames-per-clip must be at least 1")
    return args


def load_excluded(nfs_root: str, lists=()) -> set[str]:
    """Clip ids on the given exclusion lists and on those under <nfs_root>/.withdrawn."""
    excluded: set[str] = set()
    paths = list(lists) + sorted(glob.glob(os.path.join(nfs_root, WITHDRAWN_DIR, "*.csv")))
    for path in paths:
        with open(path, newline="") as f:
            reader = csv.DictReader(f)
            if "clip_id" not in (reader.fieldnames or []):
                raise ValueError(f"{path}: no clip_id column")
            excluded.update(row["clip_id"].strip() for row in reader if row["clip_id"])
    return excluded


def write_shard(rows: list[dict], out_path) -> None:
    """Write all rows with the fixed schema, replacing the file in one step."""
    tmp = f"{out_path}.tmp"
    pq.write_table(pa.Table.from_pylist(rows, schema=SHARD_SCHEMA), tmp)
    os.replace(tmp, str(out_path))


def has_score(row: dict) -> bool:
    """False for a clip that could not be scored. Older shards give such a clip the
    score 0.5, and some of them lack the frame count for every clip."""
    return bool(row.get("n_frames_sampled")) or row.get("perception_score") not in (None, 0.5)


def load_shard(path: Path) -> dict[str, dict]:
    """The stored rows by clip id; empty when there is no file yet.

    A file that cannot be read is moved aside, so that this run does not overwrite
    what may still be in it.
    """
    if not path.exists():
        return {}
    try:
        rows = {r["clip_id"]: r for r in pq.read_table(str(path)).to_pylist()}
    except Exception as e:
        aside = f"{path}.unreadable-{time.strftime('%Y%m%dT%H%M%S')}"
        os.replace(path, aside)
        print(f"[bevfusion-runner] cannot read {path} ({e}); moved it to {aside} and "
              "starting a new file", flush=True)
        return {}
    for row in rows.values():
        if not has_score(row):
            row["perception_score"] = None
    return rows


def load_clip_ids(path: str, shard_id: int, n_shards: int, max_clips: int):
    """Stable shard via hashlib.md5 (matches camera_perception_scorer pattern)."""
    import hashlib
    if path.endswith(".parquet"):
        ids = pq.read_table(path).column("clip_id").to_pylist()
    else:
        with open(path) as f:
            r = csv.DictReader(f)
            ids = [row["clip_id"] for row in r]
    shard_ids = [c for c in ids
                 if int(hashlib.md5(c.encode()).hexdigest()[:4], 16) % n_shards == shard_id]
    if max_clips:
        shard_ids = shard_ids[:max_clips]
    return shard_ids


def find_files_for_clip(nfs_root: str, clip_id: str):
    """Locate camera mp4s + lidar parquet for a clip via filesystem glob.

    Cheaper alternative to querying canonical Camera/Lidar from inside this
    container — keeps the bevfusion image free of pyspark.
    """
    import glob as globmod
    cams: dict[str, str | None] = {}
    for sensor in CAMERA_SENSORS:
        matches = globmod.glob(
            f"{nfs_root}/camera/{sensor}/*/{clip_id}.{sensor}.mp4"
        )
        cams[sensor] = matches[0] if matches else None
    lidar_matches = globmod.glob(
        f"{nfs_root}/lidar/lidar_top_360fov/*/{clip_id}.lidar_top_360fov.parquet"
    )
    return cams, (lidar_matches[0] if lidar_matches else None)


def sample_frame_indices(n_frames: int, total: int) -> list[int]:
    """Evenly-spaced indices across the clip, inclusive of first and last."""
    if total <= n_frames:
        return list(range(total))
    if n_frames == 1:
        return [0]
    return [round(i * (total - 1) / (n_frames - 1)) for i in range(n_frames)]


def camera_frame_times(mp4_path: str) -> list[tuple[int, int]] | None:
    """(timestamp, frame_index) of every frame of a video, sorted by time, from the
    `.timestamps.parquet` sidecar next to it. None when there is no usable sidecar."""
    sidecar = mp4_path[: -len(".mp4")] + ".timestamps.parquet"
    if not mp4_path.endswith(".mp4") or not os.path.isfile(sidecar):
        return None
    try:
        d = pq.read_table(sidecar).to_pydict()
        times = d["timestamp"]
    except Exception:
        return None
    index = d.get("frame_index") or list(range(len(times)))
    pairs = sorted((t, i) for t, i in zip(times, index) if t is not None and i is not None)
    return pairs or None


def lidar_spin_times(lidar_parquet: str) -> list[float | None] | None:
    """One time per spin, in file order: the middle of the sweep when both ends are
    recorded, else whichever timestamp column the file has. None when it has none."""
    try:
        f = pq.ParquetFile(lidar_parquet)
        names = f.schema_arrow.names
        if "spin_start_timestamp" in names and "spin_end_timestamp" in names:
            d = f.read(columns=["spin_start_timestamp", "spin_end_timestamp"]).to_pydict()
            return [None if a is None and b is None
                    else (a if b is None else b if a is None else (a + b) / 2)
                    for a, b in zip(d["spin_start_timestamp"], d["spin_end_timestamp"])]
        column = next((c for c in ("spin_start_timestamp", "spin_end_timestamp",
                                   "reference_timestamp", "timestamp_us", "timestamp")
                       if c in names), None)
        return f.read(columns=[column]).column(0).to_pylist() if column else None
    except Exception:
        return None


def plan_samples(n_frames: int, spin_times, frame_times: dict,
                 max_gap_us: int = MAX_PAIR_GAP_US):
    """Choose the moments to score and, for each, the lidar spin and the frame of
    every camera that belong to it.

    spin_times: time of each lidar spin (index = row in the lidar parquet).
    frame_times: {sensor: [(timestamp, frame_index), ...] sorted by timestamp}.

    The moments are up to `n_frames` lidar spins spread evenly over the time
    window that every stream covers. A moment is kept only if every camera has a
    frame within `max_gap_us` of the spin. Returns (spin_indices,
    {sensor: frame_indices}); all lists have one entry per kept moment.
    """
    empty = ([], {s: [] for s in frame_times})
    spins = sorted((t, i) for i, t in enumerate(spin_times or []) if t is not None)
    if not spins or not frame_times or any(not pairs for pairs in frame_times.values()):
        return empty
    start = max([spins[0][0]] + [pairs[0][0] for pairs in frame_times.values()])
    end = min([spins[-1][0]] + [pairs[-1][0] for pairs in frame_times.values()])
    shared = [(t, i) for t, i in spins if start <= t <= end]
    if not shared:
        return empty
    spin_indices: list[int] = []
    frame_indices: dict = {s: [] for s in frame_times}
    for pick in sample_frame_indices(n_frames, len(shared)):
        t, spin = shared[pick]
        chosen = {}
        for sensor, pairs in frame_times.items():
            k = bisect.bisect_left(pairs, (t,))
            near = min((c for c in (k - 1, k) if 0 <= c < len(pairs)),
                       key=lambda c: abs(pairs[c][0] - t))
            if abs(pairs[near][0] - t) > max_gap_us:
                break
            chosen[sensor] = pairs[near][1]
        else:
            spin_indices.append(spin)
            for sensor, frame in chosen.items():
                frame_indices[sensor].append(frame)
    return spin_indices, frame_indices


def plan_samples_by_index(n_frames: int, n_spins: int, frame_counts: dict):
    """Fallback when a stream has no timestamps: the same fraction of every stream.
    Positions still correspond, but only as well as the streams' lengths agree."""
    n = min([n_frames, n_spins] + list(frame_counts.values()))
    if n <= 0:
        return [], {s: [] for s in frame_counts}

    def spread(total):
        return [0] if n == 1 else [round(j * (total - 1) / (n - 1)) for j in range(n)]

    return spread(n_spins), {s: spread(total) for s, total in frame_counts.items()}


def video_frame_count(mp4_path: str) -> int:
    cap = cv2.VideoCapture(mp4_path)
    try:
        return int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) if cap.isOpened() else 0
    finally:
        cap.release()


def extract_camera_frames(mp4_path: str, indices: list[int]) -> list[np.ndarray | None]:
    """The RGB frame (H,W,3 uint8) at each requested frame index, in the same
    order; None where the frame could not be decoded, so positions keep matching
    the other streams."""
    frames: list[np.ndarray | None] = [None] * len(indices)
    cap = cv2.VideoCapture(mp4_path)
    try:
        if not cap.isOpened():
            return frames
        for k, idx in enumerate(indices):
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if ok:
                frames[k] = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    finally:
        cap.release()
    return frames


def decode_lidar_frames(lidar_parquet: str, indices: list[int]) -> list[np.ndarray | None]:
    """The point cloud ((M,3+) float32) of each requested spin, in the same order;
    None where it could not be decoded.

    Lidar parquet rows are individual spins with a Draco-encoded blob in
    `draco_encoded_pointcloud`.
    """
    clouds: list[np.ndarray | None] = [None] * len(indices)
    try:
        import DracoPy
        blobs = pq.read_table(
            lidar_parquet, columns=["draco_encoded_pointcloud"]
        ).column("draco_encoded_pointcloud").to_pylist()
    except Exception:
        return clouds
    for k, idx in enumerate(indices):
        try:
            clouds[k] = np.asarray(DracoPy.decode(blobs[idx]).points, dtype=np.float32)
        except Exception:
            continue
    return clouds


def perception_score_from_detections(per_frame_results: list[dict]) -> dict:
    """Aggregate per-frame BEVFusion outputs into a per-clip difficulty score.

    Inputs: list of dicts with keys:
        n_detections (int)
        max_conf (float in [0,1])
        class_counts (dict[str,int])

    Composite score uses temporal-consistency signals:
      - high std of n_detections across frames → unstable scene
      - low mean max_conf → model uncertain
      - high class diversity → multiple object types
      - presence of small/dynamic actors (peds, cyclists)
    """
    if not per_frame_results:
        # Nothing was measured, so there is no score: Gold treats every clip with a
        # perception score as one whose sensor data were looked at. The columns are
        # present but NULL so that every row of a shard has the same ones.
        return {"n_frames_sampled": 0, **{name: None for name in STAT_COLUMNS},
                "perception_score": None}
    n_dets = np.array([r["n_detections"] for r in per_frame_results], dtype=np.float32)
    confs = np.array([r["max_conf"] for r in per_frame_results], dtype=np.float32)

    # Aggregate class counts
    all_classes: dict[str, int] = {}
    for r in per_frame_results:
        for k, v in r.get("class_counts", {}).items():
            all_classes[k] = all_classes.get(k, 0) + v
    total = sum(all_classes.values())
    if total > 0:
        probs = np.array([v / total for v in all_classes.values()], dtype=np.float32)
        entropy = float(-(probs * np.log(probs + 1e-12)).sum())
        max_entropy = math.log(max(len(all_classes), 1))
        class_diversity = entropy / max_entropy if max_entropy > 0 else 0.0
    else:
        class_diversity = 0.0

    driving_obj_keys = {"car", "truck", "bus", "pedestrian", "bicycle", "motorcycle"}
    driving_obj_count = float(sum(all_classes.get(k, 0) for k in driving_obj_keys)) / max(len(per_frame_results), 1)

    n_det_var_norm = float(min(1.0, n_dets.std() / 5.0))   # std=5 → max
    conf_uncertainty = float(1.0 - confs.mean())
    driving_obj_norm = float(min(1.0, driving_obj_count / 20.0))

    composite = (
        0.35 * n_det_var_norm
        + 0.25 * conf_uncertainty
        + 0.20 * class_diversity
        + 0.20 * driving_obj_norm
    )

    return {
        "n_frames_sampled": len(per_frame_results),
        "mean_n_detections": float(n_dets.mean()),
        "std_n_detections": float(n_dets.std()),
        "mean_max_conf": float(confs.mean()),
        "std_max_conf": float(confs.std()),
        "class_diversity": class_diversity,
        "driving_obj_count": driving_obj_count,
        "perception_score": float(min(max(composite, 0.0), 1.0)),
    }


def main():
    args = parse_args()
    print(f"[bevfusion-runner] shard {args.shard_id}/{args.n_shards}, "
          f"frames_per_clip={args.frames_per_clip}, gpu={args.gpu}", flush=True)

    # Defer heavy imports until after argparse so --help is fast
    import torch
    from mmdet3d.apis import init_model

    torch.cuda.set_device(args.gpu)
    model = init_model(args.config, args.checkpoint,
                       device=f"cuda:{args.gpu}")
    print(f"[bevfusion-runner] model loaded", flush=True)

    clip_ids = load_clip_ids(args.clip_list, args.shard_id,
                             args.n_shards, args.max_clips)
    excluded = load_excluded(args.nfs_root, args.exclude_list)
    n_listed = len(clip_ids)
    clip_ids = [c for c in clip_ids if c not in excluded]
    print(f"[bevfusion-runner] {len(clip_ids):,} clips in shard "
          f"{args.shard_id}", flush=True)
    if len(clip_ids) != n_listed:
        print(f"[bevfusion-runner] skipping {n_listed - len(clip_ids)} clip(s) withdrawn "
              "upstream or not in the local clip index", flush=True)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / f"bevfusion_shard_{args.shard_id:02d}_of_{args.n_shards:02d}.parquet"

    # Start from the stored rows: each one stays until its clip has been scored
    # again, whatever ends this run early. Only withdrawn clips are taken out.
    settings = {"pairing_version": PAIRING_VERSION,
                "frames_per_clip": args.frames_per_clip, "score_thr": args.score_thr}

    def is_current(row):
        return all(row.get(name) == value for name, value in settings.items())

    stored = load_shard(out_path)
    rows = {c: r for c, r in stored.items() if c not in excluded}
    # A clip that could not be scored last time is tried again.
    done = {c for c, r in rows.items()
            if args.resume and r.get("n_frames_sampled") and is_current(r)}
    if stored:
        print(f"[bevfusion-runner] {out_path.name} holds {len(stored):,} rows: "
              f"{len(done):,} up to date, {len(rows) - len(done):,} kept until their clip "
              f"is scored again, {len(stored) - len(rows):,} dropped (withdrawn)", flush=True)

    t0 = time.time()
    n_tried = 0
    n_index_paired = 0   # clips whose streams had to be paired without timestamps
    for i, clip_id in enumerate(clip_ids):
        if clip_id in done:
            continue
        n_tried += 1
        cams, lidar_path = find_files_for_clip(args.nfs_root, clip_id)

        # Run BEVFusion per sampled moment. The multimodal fusion path needs the
        # lidar and all CAM_ORDER cameras; a clip that lacks one has no score.
        per_frame = []
        missing = [s for s in CAMERA_SENSORS if not cams.get(s)]
        if not lidar_path:
            missing.append("lidar")
        if missing:
            print(f"  [skip-frames] {clip_id}: missing {missing}", flush=True)
        else:
            # One lidar spin and, from every camera, the frame taken closest to
            # it. When a stream has no timestamps, or the timestamps share no
            # window, fall back to the same fraction of every stream.
            spin_idx, frame_idx = [], {}
            spin_times = lidar_spin_times(lidar_path)
            frame_times = {s: camera_frame_times(cams[s]) for s in CAMERA_SENSORS}
            if spin_times and all(frame_times.values()):
                spin_idx, frame_idx = plan_samples(
                    args.frames_per_clip, spin_times, frame_times)
            if not spin_idx:
                n_index_paired += 1
                try:
                    n_spins = pq.ParquetFile(lidar_path).metadata.num_rows
                except Exception:
                    n_spins = 0
                spin_idx, frame_idx = plan_samples_by_index(
                    args.frames_per_clip, n_spins,
                    {s: video_frame_count(cams[s]) for s in CAMERA_SENSORS})
            lidar_pcs = decode_lidar_frames(lidar_path, spin_idx)
            cam_frames = {s: extract_camera_frames(cams[s], frame_idx[s])
                          for s in CAMERA_SENSORS}
            for fi in range(len(spin_idx)):
                # a moment is used only if every stream decoded for it
                if lidar_pcs[fi] is None or any(cam_frames[s][fi] is None
                                                for s in CAMERA_SENSORS):
                    print(f"  [WARN] {clip_id} moment {fi}: a stream failed to decode; "
                          "moment skipped", flush=True)
                    continue
                try:
                    # Assemble the 6-cam stack in CAM_ORDER, resized to the
                    # config's image size (cv2 wants (W, H)); pixels stay 0-255.
                    cam_imgs = [
                        cv2.resize(cam_frames[s][fi], (IMAGE_HW[1], IMAGE_HW[0]))
                        for s in CAM_ORDER
                    ]
                    per_frame.append(
                        run_frame(model, lidar_pcs[fi], cam_imgs,
                                  score_thr=args.score_thr))
                except Exception as e:
                    print(f"  [WARN] {clip_id} frame {fi}: {e}", flush=True)

        # A clip that cannot be scored this time keeps the score it has.
        if per_frame or not has_score(rows.get(clip_id, {})):
            rows[clip_id] = {
                "clip_id": clip_id,
                **perception_score_from_detections(per_frame),
                "shard_id": args.shard_id,
                "scored_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                **settings,
            }

        if n_tried % 50 == 0 or (i + 1) == len(clip_ids):
            elapsed = time.time() - t0
            rate = n_tried / elapsed if elapsed > 0 else 0
            print(f"  [{i+1}/{len(clip_ids)}] {elapsed:.0f}s, {rate:.2f} clips/s",
                  flush=True)

        # Periodic checkpoint write so a crash (with --resume) loses minutes,
        # not hours. At ~39s/clip, every 50 clips ≈ 30 min between writes; each
        # write rewrites the whole (small) shard parquet, which is cheap.
        if n_tried % 50 == 0:
            write_shard(list(rows.values()), out_path)

    write_shard(list(rows.values()), out_path)
    print(f"[bevfusion-runner] wrote {len(rows):,} rows to {out_path}", flush=True)
    n_old = sum(has_score(r) and not is_current(r) for r in rows.values())
    if n_old:
        print(f"[bevfusion-runner] {n_old:,} of them still come from another camera/lidar "
              "pairing or from other --frames-per-clip or --score-thr values and are not "
              "comparable with the rest. Run the whole clip list to score them again; a "
              "clip whose files cannot be read keeps its row.", flush=True)
    if n_index_paired:
        print(f"[bevfusion-runner] {n_index_paired:,} clip(s) could not be sampled by "
              "timestamp (a stream without timestamps, or no shared time window) and "
              "were sampled by frame position instead", flush=True)


if __name__ == "__main__":
    main()
