"""Write the actor-gated camera-only perceptual score consumed by edge_case_scorer.

Raw camera_low_conf over-flags empty scenes (25% of clips have 0 detections -> 1.0,
but they have low actor load -> they are EMPTY, not hard). Gate: count camera
perceptual difficulty only where obstacle.offline says actors are present (via the
behavioral axes). Empties -> 0. Output: .camera_perception/camera_gated.parquet
(clip_id, low_conf, raw_low_conf, cam_ndet, bgr_input). `bgr_input` comes from the camera
scores and is false where the detector saw red and blue swapped (see
camera_perception_runner.py). See cosmos_augmentation/FINDINGS.md.
"""
import os, sys
import pyarrow as pa, pyarrow.parquet as pq

ROOT = os.environ.get("NFS_ROOT", "netai-e2e/nvidia-physicalai-av-subset")
CAM = f"{ROOT}/.camera_perception/camera_perception.parquet"
BEH = f"{ROOT}/.behavioral/behavioral_shard_00_of_01.parquet"
OUT = f"{ROOT}/.camera_perception/camera_gated.parquet"


def read(path, written_by):
    """Columns of an input file. Without rows there is nothing to write from: stop and
    leave the gated file of an earlier run as it is."""
    if not os.path.exists(path):
        sys.exit(f"{os.path.abspath(path)} does not exist. {written_by} NFS_ROOT names another dataset root.")
    columns = pq.read_table(path).to_pydict()
    if not columns.get("clip_id"):
        sys.exit(f"{path} holds no clips. {written_by} {OUT} was not written.")
    return columns


cam = read(CAM, "planning/camera_perception_runner.py writes it; a run split with NSHARDS writes shards, "
                "which planning/analyze_camera_perception.py joins into it.")
beh = read(BEH, "planning/behavioral_runner.py writes it.")
B = {c: i for i, c in enumerate(beh["clip_id"])}


def present(c):
    i = B.get(c)
    if i is None:
        return True   # no behavioral info -> don't gate out
    return (beh["conflict"][i] > 0 or beh["vru"][i] > 0
            or beh["multidir"][i] > 1 or beh["closing"][i] > 0)


bgr = cam.get("bgr_input") or [None] * len(cam["clip_id"])
rows = [{"clip_id": c, "low_conf": (float(lc) if present(c) else 0.0),
         "raw_low_conf": float(lc), "cam_ndet": float(nd), "bgr_input": bool(b)}
        for c, lc, nd, b in zip(cam["clip_id"], cam["camera_low_conf"], cam["cam_ndet"], bgr)]
schema = pa.schema([("clip_id", pa.string()), ("low_conf", pa.float64()), ("raw_low_conf", pa.float64()),
                    ("cam_ndet", pa.float64()), ("bgr_input", pa.bool_())])
try:
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), OUT + ".tmp")
    os.replace(OUT + ".tmp", OUT)
except BaseException:      # a full disk, for one: the old file stays as it is
    if os.path.exists(OUT + ".tmp"):
        os.remove(OUT + ".tmp")
    raise
g = [r["low_conf"] for r in rows]
print(f"wrote camera_gated.parquet: {len(rows)} clips; gated low_conf mean="
      f"{sum(g)/len(g):.3f}, hard(>0.6)={100*sum(v>0.6 for v in g)/len(g):.1f}%")
unknown = sum(1 for r in rows if r["clip_id"] not in B)
if unknown:
    print(f"  {unknown} clips have no row in {BEH} and are not gated: they have no readable label file, "
          "or the file is from a version of behavioral_runner.py that left out clips without boxes")
swapped = sum(1 for r in rows if not r["bgr_input"])
if swapped:
    print(f"  {swapped} clips were scored with red and blue swapped: planning/camera_perception_runner.py "
          "scores them again")
