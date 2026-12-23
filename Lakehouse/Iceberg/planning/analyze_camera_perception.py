"""Merge camera-only perception shards + quantify divergence from lidar-fused.

The divergence (clips HARD for the camera-only detector but EASY for fused BEVFusion)
is the population the consumer's camera-only final product will struggle with that the
current fused perceptual axis rates easy — the whole reason to re-point the axis.

The merged file is .camera_perception/camera_perception.parquet, the one that
write_camera_gated.py reads. camera_perception_runner.py writes it itself when it runs
without shards; then there is nothing to merge, only the comparison below.
"""
import glob, os, sys
import numpy as np, pyarrow as pa, pyarrow.parquet as pq

# Clips withdrawn upstream do not come back out of old shards
# (nvidia_ingestion/withdrawn.py: plain Python, no Spark).
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from nvidia_ingestion.withdrawn import withdrawn_clip_ids  # noqa: E402

ROOT = os.environ.get("NFS_ROOT", "netai-e2e/nvidia-physicalai-av-subset")
CAM = f"{ROOT}/.camera_perception"
FUSED = f"{ROOT}/.perception_bevfusion"
MERGED = f"{CAM}/camera_perception.parquet"
SCHEMA = pa.schema([("clip_id", pa.string()), ("cam_max_conf", pa.float64()),
                    ("camera_low_conf", pa.float64()), ("cam_ndet", pa.float64()),
                    ("bgr_input", pa.bool_())])


def ranknorm(x):
    x = np.asarray(x, float); o = x.argsort(); r = np.empty(len(x)); r[o] = np.arange(len(x))
    return r / max(1, len(x) - 1)


def spearman(a, b):
    return float(np.corrcoef(ranknorm(a), ranknorm(b))[0, 1])


# Merge camera shards. The files of several runs can lie side by side (another number of
# shards, or a merged file from a run without shards), so a clip can be in more than one.
# It gets one row: a row scored on BGR frames before one that was not (see
# camera_perception_runner.py), then the one in the newest file. The merged file is one of
# them, so a shard that is missing now takes no clip out of it.
shards = glob.glob(f"{CAM}/camera_perception_shard_*.parquet")
files = shards + ([MERGED] if os.path.exists(MERGED) else [])
withdrawn = withdrawn_clip_ids(ROOT)
camd = {}
for f in sorted(files, key=lambda f: (os.path.getmtime(f), f)):
    try:
        rows = pq.read_table(f).to_pylist()
    except Exception as e:
        sys.exit(f"cannot read {f} ({type(e).__name__}: {e}): nothing was merged")
    for row in rows:
        c = row["clip_id"]
        row["bgr_input"] = bool(row.get("bgr_input"))      # files of earlier versions lack it
        if c not in withdrawn and (c not in camd or row["bgr_input"] or not camd[c]["bgr_input"]):
            camd[c] = row
if not camd:
    sys.exit(f"no camera scores in {os.path.abspath(CAM)}: planning/camera_perception_runner.py writes them. "
             "NFS_ROOT names another dataset root.")
if shards:
    try:
        pq.write_table(pa.Table.from_pylist(list(camd.values()), schema=SCHEMA), MERGED + ".tmp")
        os.replace(MERGED + ".tmp", MERGED)
    except BaseException:      # a full disk, for one: the old file stays as it is
        if os.path.exists(MERGED + ".tmp"):
            os.remove(MERGED + ".tmp")
        raise
    print(f"merged {len(camd)} camera clips -> camera_perception.parquet")
swapped = sum(1 for row in camd.values() if not row["bgr_input"])
if swapped:
    print(f"  {swapped} of {len(camd)} were scored with red and blue swapped: "
          "planning/camera_perception_runner.py scores them again")

# Fused. A clip without a value had no frame that BEVFusion could score, which says
# nothing about its difficulty (no detection is 0.0): it is left out.
fused, unscored = {}, set()
for f in sorted(glob.glob(f"{FUSED}/bevfusion_shard_*.parquet")):
    for row in pq.read_table(f).to_pylist():
        if row.get("mean_max_conf") is None:
            unscored.add(row["clip_id"])
        else:
            fused[row["clip_id"]] = row["mean_max_conf"]
print(f"fused clips: {len(fused)}"
      + (f" ({len(unscored - set(fused))} more could not be scored and are left out)" if unscored else ""))

common = [c for c in camd if c in fused]
if not common:
    print("no clip has a camera score and a fused one: nothing to compare")
    sys.exit()
cam_lc = np.array([camd[c]["camera_low_conf"] for c in common])   # camera_low_conf (high=hard)
fused_lc = np.array([1.0 - fused[c] for c in common])      # fused low_conf
print(f"\ncommon clips: {len(common)}")
print(f"camera_low_conf : mean={cam_lc.mean():.3f}  std={cam_lc.std():.3f}")
print(f"fused  low_conf : mean={fused_lc.mean():.3f}  std={fused_lc.std():.3f}")
print(f"Spearman rho(camera, fused) = {spearman(cam_lc, fused_lc):.3f}   (low => measure different difficulty)")

# divergence: hard-for-camera (top quartile) but easy-for-fused (bottom half)
cr = ranknorm(cam_lc); fr = ranknorm(fused_lc)
div = (cr >= 0.75) & (fr <= 0.50)
print(f"\nDIVERGENCE (camera-hard top-25% AND fused-easy bottom-50%): "
      f"{int(div.sum())} clips ({100*div.mean():.1f}%)")
print("  -> camera-only final product struggles here; current fused axis rates them easy")

# OOD AUC (note: OOD is a behavioral label; camera-perceptual is a different axis)
if os.path.exists("/tmp/conf/clips.txt"):
    lab = {c: int(o) for c, o in (l.strip().split(",") for l in open("/tmp/conf/clips.txt") if l.strip())}
    ev = [(camd[c]["camera_low_conf"], lab[c]) for c in camd if c in lab]
    if ev:
        pos = [v for v, o in ev if o]; neg = [v for v, o in ev if not o]
        al = sorted(ev, key=lambda p: p[0]); rs = sum(i + 1 for i, p in enumerate(al) if p[1])
        auc = (rs - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))
        print(f"\ncamera_low_conf OOD AUC = {auc:.3f} (N={len(ev)}; OOD is behavioral, expect modest)")
print(">>> ANALYSIS DONE")
