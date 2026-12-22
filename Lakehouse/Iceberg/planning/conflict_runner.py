#!/usr/bin/env python3
"""Agent-conflict difficulty sub-score (production) — GPU-free, obstacle.offline.

Validated facet (VALIDITY_REPORT-style battery: scene-driven; OOD AUC ~0.65,
the best of the conflict variants = simple forward-zone proximity). Computes,
per clip, the forward-zone (x in [0,40] m, |y| < 8 m, rig frame) inverse-distance
agent load, averaged over 3 decision times (obstacle.offline is per-track time
series → reconstruct each time by each track's nearest detection within 0.1 s),
then rank-normalizes to [0,1].

Writes <NFS>/.conflict/conflict_shard_00_of_01.parquet
  (clip_id, conflict_score in [0,1], conflict_load), read by
  edge_case_scorer._load_conflict_scores. Detachable (same contract as
  perception/planning): removal = delete this + the loader hook + the weight.
"""
import glob, io, math, os, statistics as st, sys, time, zipfile
import pyarrow as pa, pyarrow.parquet as pq

# Clips withdrawn upstream, or on disk without an index entry, are not read
# (nvidia_ingestion/withdrawn.py: plain Python, no Spark).
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from nvidia_ingestion.withdrawn import withdrawn_clip_ids  # noqa: E402

_C = "/mnt/netai-e2e/nvidia-physicalai-av-subset"
# NFS_ROOT overrides the dataset root (same knob as write_camera_gated.py), so the
# axis can be scored over a local slice such as evaluation/.av_slice_nurec.
ROOT = os.environ.get("NFS_ROOT") or (_C if os.path.isdir(_C) else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "netai-e2e", "nvidia-physicalai-av-subset"))
OO = f"{ROOT}/labels/obstacle.offline"
OUT = f"{ROOT}/.conflict"
FRACS = [0.3, 0.5, 0.7]
WIN = 100_000  # 0.1 s


def clip_load(d):
    """simple forward-zone inverse-distance agent load, averaged over decision times."""
    n = len(d["timestamp_us"])
    if n == 0:
        return 0.0
    tracks = {}
    for i in range(n):
        tracks.setdefault(d["track_id"][i], []).append(i)
    ts = d["timestamp_us"]; tmin, tmax = min(ts), max(ts)
    loads = []
    for fr in FRACS:
        T = tmin + fr * (tmax - tmin)
        load = 0.0
        for ids in tracks.values():
            j = min(ids, key=lambda i: abs(ts[i] - T))
            if abs(ts[j] - T) > WIN:
                continue
            x, y = d["center_x"][j], d["center_y"][j]
            if 0 < x < 40 and abs(y) < 8:
                load += 1.0 / (1.0 + math.hypot(x, y))
        loads.append(load)
    return st.mean(loads)


def _rank_norm(xs):
    """Rank-normalize to [0,1]; equal values share the mean of their ranks, so the
    result does not depend on the order the clips were read in."""
    n = len(xs); r = [0.0] * n
    if n < 2:
        return r
    order = sorted(range(n), key=lambda i: xs[i])
    i = 0
    while i < n:
        j = i
        while j + 1 < n and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2.0 / (n - 1)
        i = j + 1
    return r


def main():
    zips = sorted(glob.glob(f"{OO}/obstacle.offline.chunk_*.zip"))
    print(f"[conflict] {len(zips)} chunks", flush=True)
    blocked = withdrawn_clip_ids(ROOT)
    skipped = 0
    rows = []
    t0 = time.time()
    for k, zp in enumerate(zips):
        try:
            zf = zipfile.ZipFile(zp)
        except Exception as e:
            print(f"  [WARN] {os.path.basename(zp)}: {e}", flush=True); continue
        for nm in zf.namelist():
            if not nm.endswith(".parquet"):
                continue
            clip = os.path.basename(nm).split(".", 1)[0]
            if clip in blocked:
                skipped += 1
                continue
            try:
                d = pq.read_table(io.BytesIO(zf.read(nm)),
                                  columns=["timestamp_us", "track_id", "center_x", "center_y"]).to_pydict()
                rows.append({"clip_id": clip, "conflict_load": clip_load(d)})
            except Exception as e:
                print(f"  [WARN] {clip[:8]}: {e}", flush=True)
        if (k + 1) % 25 == 0:
            print(f"[conflict] {k+1}/{len(zips)} chunks, {len(rows)} clips ({(k+1)/(time.time()-t0):.1f} ch/s)", flush=True)

    if skipped:
        print(f"[conflict] skipped {skipped} clip(s) withdrawn upstream or not in the local "
              "clip index", flush=True)

    # rank-normalize load -> conflict_score in [0,1]; clips with the same load
    # (all the zero-load ones, for a start) share one score
    scored_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    for row, score in zip(rows, _rank_norm([r["conflict_load"] for r in rows])):
        row["conflict_score"] = score
        row["scored_at"] = scored_at

    os.makedirs(OUT, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), f"{OUT}/conflict_shard_00_of_01.parquet")
    ld = [r["conflict_load"] for r in rows]
    print(f"[conflict] wrote {len(rows)} clips; load mean={st.mean(ld):.3f} "
          f"max={max(ld):.2f} zero-frac={sum(1 for x in ld if x==0)/len(ld):.2f}", flush=True)
    print(">>> CONFLICT RUNNER DONE", flush=True)


if __name__ == "__main__":
    main()
