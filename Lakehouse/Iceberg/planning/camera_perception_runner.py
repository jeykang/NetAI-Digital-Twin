#!/usr/bin/env python3
"""Camera-ONLY perception difficulty axis (for the camera-only downstream endgame).

The production perceptual axis uses lidar-fused BEVFusion confidence, which is
night/weather-robust (lidar masks camera degradation) -> it under-rates exactly the
clips the consumer's camera-only final product will struggle with. This runner
measures perception difficulty with a CAMERA-ONLY detector (YOLO), mirroring the
existing mean_max_conf definition so it can swap into the difficulty union.

Per clip: sample FRACS front-camera frames, run YOLO over AD-relevant classes, take
the per-frame max confidence, average -> cam_max_conf. camera_low_conf = 1 - that
(high = hard to perceive). Writes <NFS>/.camera_perception/camera_perception.parquet
(clip_id, cam_max_conf, camera_low_conf, cam_ndet, bgr_input), or with SHARD=i NSHARDS=n
one camera_perception_shard_<i>_of_<n>.parquet each, which analyze_camera_perception.py
joins into that file. v1 = YOLO-2D (front-wide); a camera-3D variant (fcos3d/pgd) is the
planned upgrade.

`bgr_input` says what the detector was given. YOLO.predict() takes numpy frames in BGR
order and swaps the channels itself. Earlier versions of this program handed it RGB
frames, so the detector saw red and blue swapped. Their files have no such column; rows
kept from them get the value false. Their confidences are not comparable with the rows
where it is true.

Every run scores all its clips again. A clip that cannot be scored keeps its row from an
earlier run, and the run then ends with exit code 1 and names it; if no clip can be
scored, the file stays as it is.
"""
import glob, os, sys, time
import numpy as np, cv2
import pyarrow as pa, pyarrow.parquet as pq
from ultralytics import YOLO

# Clips withdrawn upstream, or on disk without an index entry, are not read
# (nvidia_ingestion/withdrawn.py: plain Python, no Spark).
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from nvidia_ingestion.withdrawn import withdrawn_clip_ids  # noqa: E402

cv2.setNumThreads(2)   # decode-bound + sharded -> limit per-process threads
SHARD = int(os.environ.get("SHARD", "0"))
NSHARDS = int(os.environ.get("NSHARDS", "1"))

_C = "/mnt/netai-e2e/nvidia-physicalai-av-subset"
# NFS_ROOT overrides the dataset root (same knob as write_camera_gated.py), so the
# axis can be scored over a local slice such as evaluation/.av_slice_nurec.
ROOT = os.environ.get("NFS_ROOT") or (_C if os.path.isdir(_C) else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "netai-e2e", "nvidia-physicalai-av-subset"))
OUT = f"{ROOT}/.camera_perception"
SENSOR = "camera_front_wide_120fov"
FRACS = [float(x) for x in os.environ.get("FRACS", "0.3,0.5,0.7").split(",")]
AD = [0, 1, 2, 3, 5, 7, 9, 11]   # person,bicycle,car,motorcycle,bus,truck,traffic light,stop sign
WEIGHTS = os.environ.get("YOLO_W", "yolo11x.pt")
DEV = int(os.environ.get("DEV", "0"))
SCHEMA = pa.schema([("clip_id", pa.string()), ("cam_max_conf", pa.float64()),
                    ("camera_low_conf", pa.float64()), ("cam_ndet", pa.float64()),
                    ("bgr_input", pa.bool_())])


def clip_of(mp4):
    return os.path.basename(mp4).split(".")[0]


def grab(mp4):
    """Frames at FRACS as OpenCV decodes them, in BGR order: what YOLO.predict() expects."""
    cap = cv2.VideoCapture(mp4); n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)); out = []
    for fr in FRACS:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(n * fr)); ok, f = cap.read()
        if ok:
            out.append(f)
    cap.release(); return out


def read_stored(path):
    """clip_id -> row of an earlier run; empty without a file, or for one without rows."""
    if not os.path.exists(path):
        return {}
    try:
        return {r["clip_id"]: r for r in pq.read_table(path).to_pylist()}
    except Exception as e:
        sys.exit(f"[campercep] cannot read the earlier scores in {path} ({type(e).__name__}: {e}). "
                 "Nothing was scored; move the file away to start without them.")


def write_rows(path, rows):
    """Replace the file in one step, so that a full disk or Ctrl-C leaves the old one.
    The temporary name does not end in .parquet, which is what readers look for."""
    tmp = path + ".tmp"
    try:
        pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMA), tmp)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def main():
    found = sorted(glob.glob(f"{ROOT}/camera/{SENSOR}/*/*.mp4"))
    if not found:
        sys.exit(f"[campercep] no videos under {ROOT}/camera/{SENSOR}/<chunk>/: nothing was scored or "
                 "written. Is the dataset mounted? NFS_ROOT names another root.")
    blocked = withdrawn_clip_ids(ROOT)           # withdrawn upstream / not in the index
    # the shards are cut before the withdrawn clips are left out, so that a list that grows
    # between two shards does not move clips from one to the other
    mine = {clip_of(p): p for p in found[SHARD::NSHARDS]}
    elsewhere = {clip_of(p) for p in found} - set(mine)
    todo = {c: p for c, p in mine.items() if c not in blocked}
    if not mine:
        print(f"[campercep] shard {SHARD}/{NSHARDS} has no clips: nothing to do", flush=True); return
    if len(todo) < len(mine):
        print(f"[campercep] skipped {len(mine) - len(todo)} clip(s) withdrawn upstream or not in "
              "the local clip index", flush=True)
    if not todo:
        sys.exit("[campercep] no other clip is left: nothing was scored or written.")
    fn = (f"{OUT}/camera_perception_shard_{SHARD:02d}_of_{NSHARDS:02d}.parquet"
          if NSHARDS > 1 else f"{OUT}/camera_perception.parquet")
    stored = read_stored(fn)

    model = YOLO(WEIGHTS)
    print(f"[campercep] shard {SHARD}/{NSHARDS}: {len(todo)} clips, detector={WEIGHTS} dev={DEV}", flush=True)
    rows = []; failed = []; t0 = time.time()
    for k, (cid, mp4) in enumerate(todo.items()):
        try:
            frames = grab(mp4)
            if not frames:
                raise RuntimeError("no frame could be decoded")
            res = model.predict(frames, conf=0.05, classes=AD, verbose=False, device=DEV)
            maxc, nd = [], []
            for r in res:
                c = r.boxes.conf.cpu().numpy()
                maxc.append(float(c.max()) if len(c) else 0.0)
                nd.append(int((c > 0.3).sum()))
            cam_max_conf = float(np.mean(maxc))
            rows.append({"clip_id": cid, "cam_max_conf": round(cam_max_conf, 4),
                         "camera_low_conf": round(1.0 - cam_max_conf, 4),
                         "cam_ndet": round(float(np.mean(nd)), 2), "bgr_input": True})
        except Exception as e:
            failed.append(cid)
            print(f"  [WARN] {cid}: {str(e)[:60]}", flush=True)
        if (k + 1) % 1000 == 0:
            print(f"[campercep] {k+1} clips ({(k+1)/(time.time()-t0):.1f} c/s)", flush=True)

    if not rows:
        sys.exit(f"[campercep] none of the {len(todo)} clips could be scored; {fn} was not written.")
    # a clip that could not be scored now, or whose video is gone, keeps its earlier row;
    # withdrawn clips do not, and clips of another shard are left to that one
    not_kept = {r["clip_id"] for r in rows} | blocked | elsewhere
    kept = [{**r, "bgr_input": bool(r.get("bgr_input"))} for c, r in stored.items() if c not in not_kept]
    os.makedirs(OUT, exist_ok=True)
    write_rows(fn, rows + kept)
    lc = [r["camera_low_conf"] for r in rows]
    print(f"[campercep] shard {SHARD} wrote {len(rows)} clips; camera_low_conf mean={np.mean(lc):.3f}", flush=True)
    if kept:
        swapped = sum(1 for r in kept if not r["bgr_input"])
        print(f"[campercep] {len(kept)} more clip(s) keep the row of an earlier run"
              + (f", {swapped} of them scored with red and blue swapped" if swapped else ""), flush=True)

    if NSHARDS == 1 and os.path.exists("/tmp/conf/clips.txt"):
        lab = {c: int(o) for c, o in (l.strip().split(",") for l in open("/tmp/conf/clips.txt") if l.strip())}
        ev = [(r["camera_low_conf"], lab[r["clip_id"]]) for r in rows if r["clip_id"] in lab]
        if ev:
            pos = [v for v, o in ev if o]; neg = [v for v, o in ev if not o]
            al = sorted(ev, key=lambda p: p[0]); rs = sum(i + 1 for i, p in enumerate(al) if p[1])
            auc = (rs - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))
            print(f"[campercep] self-check OOD AUC = {auc:.3f} (N={len(ev)}; note: OOD is behavioral, "
                  f"camera-perceptual is a different difficulty type)", flush=True)
    if failed:
        sys.exit(f"[campercep] {len(failed)} of {len(todo)} clips could not be scored (reasons above): "
                 + ", ".join(failed[:20]) + (", ..." if len(failed) > 20 else ""))
    print(">>> CAMERA PERCEPTION DONE", flush=True)


if __name__ == "__main__":
    main()
