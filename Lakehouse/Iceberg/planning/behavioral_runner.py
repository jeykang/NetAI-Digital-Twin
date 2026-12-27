#!/usr/bin/env python3
"""Best-effort multi-axis BEHAVIORAL difficulty scorer (GPU-free).

Generalizes conflict_runner.py: instead of one agent-proximity axis, it computes a
set of agent-interaction axes and combines the ones the input dataset can actually
support. Each axis declares the box fields it needs ({pos, class, track}); axes
whose inputs are absent are silently dropped and the remaining weights renormalize
— so the scorer runs on any dataset's agent labels, using all available axes.

Axes (from the 2026-06-27 battery; combined CV-AUC 0.745 vs single conflict 0.65):
  conflict (pos)     forward-zone inverse-distance load   [validated core]
  multidir (pos)     # quadrants occupied (boxed-in)
  closing  (pos,track) # forward agents approaching
  vru      (pos,class) vulnerable-road-user count near
  cls_div  (class)   agent-class entropy (scene heterogeneity)
  rare     (class)   rare/unusual agent class present
Perception axes (low_conf, det_count) fold in via .perception when present.

Per-axis values are rank-normalized over the scored population, then combined as a
weighted mean over the axes present for each clip. Output: <NFS>/.behavioral/
behavioral_shard_00_of_01.parquet (clip_id, behavioral_score, + per-axis values and
ranks). Detachable; consumed by edge_case_scorer as the behavioral leg of the
difficulty union.

A label file without boxes is an empty road: its clip gets a row with 0 on every axis.
A clip whose label file cannot be read, or is not there, keeps the axis values of an
earlier run (its scored_at tells which); the ranks are computed again over all rows.
With unreadable label files the run ends with exit code 1 and names them; without any
label archive, or if nothing can be scored, the file stays as it is.

Porting to another dataset = swap `read_boxes()` for that dataset's agent-label
reader (return whatever fields it has); everything else adapts automatically.
"""
import glob, math, os, statistics as st, sys, time, zipfile
import pyarrow as pa, pyarrow.parquet as pq

# Clips withdrawn upstream, or on disk without an index entry, are not read
# (nvidia_ingestion/withdrawn.py: plain Python, no Spark).
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from nvidia_ingestion.parquet_in_zip import read_from_zip  # noqa: E402
from nvidia_ingestion.withdrawn import withdrawn_clip_ids  # noqa: E402

_C = "/mnt/netai-e2e/nvidia-physicalai-av-subset"
# NFS_ROOT overrides the dataset root (same knob as write_camera_gated.py), so the
# axis can be scored over a local slice such as evaluation/.av_slice_nurec.
ROOT = os.environ.get("NFS_ROOT") or (_C if os.path.isdir(_C) else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "netai-e2e", "nvidia-physicalai-av-subset"))
OO = f"{ROOT}/labels/obstacle.offline"
OUT = f"{ROOT}/.behavioral"
FRACS = [0.3, 0.5, 0.7]; WIN = 100_000
# class -> category mapping (dataset-configurable; unmapped classes are ignored by
# the semantic axes but still counted by geometry axes)
VRU = {"person", "rider", "stroller", "animal"}
RARE = {"animal", "other_vehicle", "train_or_tram_car", "protruding_object", "stroller"}

# axis -> (weight, required field-categories)
AXES = {
    "conflict": (0.30, {"pos"}),
    "multidir": (0.10, {"pos"}),
    "closing":  (0.10, {"pos", "track"}),
    "vru":      (0.20, {"pos", "class"}),
    "cls_div":  (0.20, {"class"}),
    "rare":     (0.10, {"class"}),
}


def read_boxes(clip):
    """NVIDIA obstacle.offline adapter. Returns dict of available fields, or None.
    Other datasets: replace this fn; provide whatever of x/y/cls/track/t you have."""
    lid = glob.glob(f"{ROOT}/lidar/lidar_top_360fov/*/{clip}.lidar_top_360fov.parquet")
    if not lid:
        return None
    ch = lid[0].split("chunk_")[1][:4]
    zp = f"{OO}/obstacle.offline.chunk_{ch}.zip"
    if not os.path.exists(zp):
        return None
    zf = zipfile.ZipFile(zp); nm = f"{clip}.obstacle.offline.parquet"
    if nm not in zf.namelist():
        return None
    d = read_from_zip(zf, nm).to_pydict()
    if not d.get("timestamp_us"):
        return None
    return {"x": d["center_x"], "y": d["center_y"], "cls": d.get("label_class"),
            "track": d.get("track_id"), "t": d.get("timestamp_us"),
            "sz": [max(a, b) for a, b in zip(d["size_x"], d["size_y"])]}


def available_fields(b):
    f = set()
    if b.get("x") is not None and b.get("y") is not None:
        f.add("pos")
    if b.get("cls") is not None:
        f.add("class")
    if b.get("track") is not None and b.get("t") is not None:
        f.add("track")
    return f


def _reconstruct(b):
    """Per decision time, the set of agents present (nearest track sample within WIN;
    if no track/time, treat all boxes as one snapshot)."""
    n = len(b["x"])
    if "track" in available_fields(b):
        tr = {}
        for i in range(n):
            tr.setdefault(b["track"][i], []).append(i)
        for t in tr:
            tr[t].sort(key=lambda i: b["t"][i])
        ts = b["t"]; tmin, tmax = min(ts), max(ts)
        for fr in FRACS:
            T = tmin + fr * (tmax - tmin); present = []
            for ids in tr.values():
                j = min(ids, key=lambda i: abs(ts[i] - T))
                if abs(ts[j] - T) <= WIN:
                    nxt = ids[ids.index(j) + 1] if ids.index(j) + 1 < len(ids) else None
                    present.append((j, nxt))
            yield present
    else:
        yield [(i, None) for i in range(n)]   # single snapshot


def compute_axes(b, active):
    """Raw per-axis values for one clip, only for `active` axes."""
    vals = {a: [] for a in active}
    ts = b.get("t")
    for present in _reconstruct(b):
        fwd = near = vru = close = 0; quad = set(); classes = {}
        for j, nxt in present:
            x, y = b["x"][j], b["y"][j]; dist = math.hypot(x, y)
            cls = b["cls"][j] if b.get("cls") else None
            if dist < 30:
                near += 1; quad.add((x > 0, y > 0))
                if cls is not None:
                    classes[cls] = classes.get(cls, 0) + 1
                    if cls in VRU:
                        vru += 1
            if 0 < x < 40 and abs(y) < 8:
                if nxt is not None and "closing" in active:
                    dt = max(1e-3, (ts[nxt] - ts[j]) / 1e6)
                    if (b["x"][nxt] - x) / dt < -0.5:
                        close += 1
        # conflict = forward inverse-distance load
        if "conflict" in active:
            load = sum(1.0 / (1.0 + math.hypot(b["x"][j], b["y"][j]))
                       for j, _ in present if 0 < b["x"][j] < 40 and abs(b["y"][j]) < 8)
            vals["conflict"].append(load)
        if "multidir" in active:
            vals["multidir"].append(len(quad))
        if "closing" in active:
            vals["closing"].append(close)
        if "vru" in active:
            vals["vru"].append(vru)
        if "cls_div" in active and classes:
            tot = sum(classes.values())
            vals["cls_div"].append(-sum((c / tot) * math.log(c / tot) for c in classes.values()))
        elif "cls_div" in active:
            vals["cls_div"].append(0.0)
        if "rare" in active:
            vals["rare"].append(1.0 if any(
                (b["cls"][j] in RARE) for j, _ in present if b.get("cls")) else 0.0)
    return {a: (st.mean(v) if v else 0.0) for a, v in vals.items()}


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


def _box_from_parquet(d):
    return {"x": d["center_x"], "y": d["center_y"], "cls": d.get("label_class"),
            "track": d.get("track_id"), "t": d.get("timestamp_us")}


def _active_axes(b):
    """The axes that the label fields of `b` support."""
    avail = available_fields(b)
    active = [a for a, (w, need) in AXES.items() if need <= avail]
    dropped = [a for a in AXES if a not in active]
    print(f"[behavioral] available fields: {sorted(avail)}", flush=True)
    print(f"[behavioral] ACTIVE axes: {active}", flush=True)
    print(f"[behavioral] DROPPED (missing inputs): {dropped}", flush=True)
    if not active:
        sys.exit("[behavioral] no axes computable for this dataset: nothing was scored or written.")
    return active


def read_stored(path):
    """clip_id -> row of an earlier run; empty without a file, or for one without rows."""
    if not os.path.exists(path):
        return {}
    try:
        return {r["clip_id"]: r for r in pq.read_table(path).to_pylist()}
    except Exception as e:
        sys.exit(f"[behavioral] cannot read the earlier scores in {path} ({type(e).__name__}: {e}). "
                 "Nothing was scored; move the file away to start without them.")


def main():
    zips = sorted(glob.glob(f"{OO}/obstacle.offline.chunk_*.zip"))
    print(f"[behavioral] {len(zips)} chunks", flush=True)
    if not zips:
        sys.exit(f"[behavioral] no label archives obstacle.offline.chunk_*.zip in {OO}: nothing was scored "
                 "or written. The labels are read out of the zip files, extracted ones are not found.")
    path = f"{OUT}/behavioral_shard_00_of_01.parquet"
    stored = read_stored(path)
    blocked = withdrawn_clip_ids(ROOT)           # withdrawn upstream / not in the index

    active = None                                # set from the first clip that can be read
    rows = []; failed = []; t0 = time.time(); n = 0
    for zp in zips:                              # open each chunk zip ONCE
        try:
            zf = zipfile.ZipFile(zp)
        except Exception as e:
            failed.append(os.path.basename(zp))
            print(f"  [WARN] {os.path.basename(zp)}: {e}", flush=True); continue
        for nm in zf.namelist():
            if not nm.endswith(".parquet"):
                continue
            cid = os.path.basename(nm).split(".", 1)[0]
            if cid in blocked:
                continue
            try:
                b = _box_from_parquet(read_from_zip(zf, nm).to_pydict())
                active = active or _active_axes(b)
                rows.append({"clip_id": cid,
                             **(compute_axes(b, active) if b["x"] else dict.fromkeys(active, 0.0))})
            except Exception as e:
                failed.append(cid)
                print(f"  [WARN] {cid}: {str(e)[:60]}", flush=True)
            n += 1
            if n % 1000 == 0:
                print(f"[behavioral] {n} clips ({n/(time.time()-t0):.0f} c/s)", flush=True)

    if not rows:
        sys.exit(f"[behavioral] no clip could be scored from the {len(zips)} archives in {OO}; "
                 f"{path} was not written.")
    # a clip that was not scored now keeps its earlier axis values, unless it was withdrawn
    not_kept = {r["clip_id"] for r in rows} | blocked
    kept = [r for c, r in stored.items() if c not in not_kept]
    if any(r.get(a) is None for r in kept for a in active):
        sys.exit(f"[behavioral] {path} has {len(kept)} clips that could not be scored now, and it was made "
                 f"without some of the axes {active}, so the two cannot be ranked together. It was left as "
                 "it is; move it away to write a file without those clips.")
    rows += [{"clip_id": r["clip_id"], **{a: r[a] for a in active}, "scored_at": r["scored_at"]} for r in kept]

    # rank-normalize each active axis over the population
    ranks = {a: _rank_norm([r[a] for r in rows]) for a in active}
    tw = sum(AXES[a][0] for a in active)   # renormalize weights over present axes
    for i, r in enumerate(rows):
        r["behavioral_score"] = sum(AXES[a][0] * ranks[a][i] for a in active) / tw
        for a in active:
            r[a + "_rank"] = round(ranks[a][i], 4)
        r.setdefault("scored_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
        r["active_axes"] = ",".join(active)

    os.makedirs(OUT, exist_ok=True)
    tmp = path + ".tmp"      # not *.parquet: readers take every parquet file of the folder
    try:
        pq.write_table(pa.Table.from_pylist(rows), tmp)
        os.replace(tmp, path)
    except BaseException:    # a full disk, for one: the old file stays as it is
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    bs = [r["behavioral_score"] for r in rows]
    print(f"[behavioral] wrote {len(rows)} clips; score mean={st.mean(bs):.3f} "
          f"axes={active} (weights renormalized over present)", flush=True)
    if kept:
        print(f"[behavioral] {len(kept)} of them had no readable label file this time and keep the axis "
              "values of an earlier run", flush=True)

    # optional self-validation vs OOD labels + conflict baseline
    if os.path.exists("/tmp/conf/clips.txt"):
        lab = {c: int(o) for c, o in (l.strip().split(",") for l in open("/tmp/conf/clips.txt") if l.strip())}
        ev = [(r["behavioral_score"], lab[r["clip_id"]]) for r in rows if r["clip_id"] in lab]
        if ev:
            pos = [v for v, o in ev if o]; neg = [v for v, o in ev if not o]
            al = sorted(ev, key=lambda p: p[0]); rs = sum(i + 1 for i, p in enumerate(al) if p[1])
            auc = (rs - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))
            print(f"[behavioral] self-check OOD AUC = {auc:.3f} (N={len(ev)}; conflict baseline ~0.65)", flush=True)
    if failed:
        sys.exit(f"[behavioral] {len(failed)} label archive(s) or file(s) could not be read (reasons above): "
                 + ", ".join(failed[:20]) + (", ..." if len(failed) > 20 else ""))
    print(">>> BEHAVIORAL RUNNER DONE", flush=True)


if __name__ == "__main__":
    main()
