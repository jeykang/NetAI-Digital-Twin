#!/usr/bin/env python3
"""Behavioral difficulty, one of Gold's signals: what the road users around the vehicle do, on several axes. GPU-free.

conflict_runner.py looks at one thing, how much traffic is close ahead. This adds what else the boxes tell. Each axis
says which columns of the boxes it needs (position, class, track). An axis whose columns the dataset does not have is
left out, and the weights of the others are scaled up, so that it runs on the boxes of any dataset with an adapter
(signals.py).

Axes (from the 2026-06-27 battery; combined CV-AUC 0.745 vs single conflict 0.65):
  conflict (pos)       load of the zone ahead, by inverse distance   [validated core]
  multidir (pos)       number of quadrants with somebody in them (boxed in)
  closing  (pos,track) how many ahead come closer
  vru      (pos,class) how many vulnerable road users are near
  cls_div  (class)     entropy of the classes near (how mixed the scene is)
  rare     (class)     somebody of a rare class is there

The values of each axis are ranked over all clips and combined as a weighted mean of the ranks. Output:
<root>/.behavioral/behavioral_shard_00_of_01.parquet (clip_id, behavioral_score, the values and ranks of the axes).
write_camera_gated.py tells empty roads from hard ones by it, select_easy_clips.py finds easy clips with it, and
evaluation/skip.py takes its axes as features.

A clip without boxes is an empty road: it gets a row with 0 on every axis. A clip whose labels cannot be read, or are
not there, keeps the axis values of an earlier run (its scored_at tells which); the ranks are computed again over all
rows. With unreadable labels the run ends with exit code 1 and names them; without any labels, or if nothing can be
scored, the file stays as it is.
"""
import math, os, statistics as st, sys, time

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from planning import signals  # noqa: E402

FILE = ".behavioral/behavioral_shard_00_of_01.parquet"
FRACS = [0.3, 0.5, 0.7]; WIN = 100_000
# Classes that are seldom seen. A dataset with other names for them says so in its adapter (`rare`), as for the
# vulnerable ones (`vulnerable`, by default scenario.VRU_CLASSES). The axes about classes ignore all other classes,
# those about places do not.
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


def compute_axes(b, active, vulnerable, unusual):
    """Raw per-axis values for one clip, only for `active` axes. The last two are sets of classes."""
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
                    if cls in vulnerable:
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
                (b["cls"][j] in unusual) for j, _ in present if b.get("cls")) else 0.0)
    return {a: (st.mean(v) if v else 0.0) for a, v in vals.items()}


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


def main(argv=()):
    options = signals.arguments(__doc__).parse_args(argv)
    adapter = signals.open_dataset(options.dataset, options.root)
    from scenario import VRU_CLASSES

    classes = getattr(adapter, "vulnerable", VRU_CLASSES), getattr(adapter, "rare", RARE)
    path = os.path.join(adapter.root, FILE)
    stored = signals.read_stored(path, "behavioral")
    active = []                                  # set from the first clip that can be read

    def rule(b):
        active[:] = active or _active_axes(b)
        return compute_axes(b, active, *classes) if b["x"] else dict.fromkeys(active, 0.0)

    rows, failed = signals.score(adapter, ("t", "track", "x", "y", "cls"), rule, "behavioral")
    if not rows:
        sys.exit(f"[behavioral] no clip could be scored ({len(failed)} could not be read); {path} was not written.")
    # a clip that was not scored now keeps its earlier axis values, unless it was withdrawn
    kept = signals.kept(stored, rows, adapter)
    if any(r.get(a) is None for r in kept for a in active):
        sys.exit(f"[behavioral] {path} has {len(kept)} clips that could not be scored now, and it was made "
                 f"without some of the axes {active}, so the two cannot be ranked together. It was left as "
                 "it is; move it away to write a file without those clips.")
    rows += [{"clip_id": r["clip_id"], **{a: r[a] for a in active}, "scored_at": r["scored_at"]} for r in kept]

    # rank-normalize each active axis over the population
    ranks = {a: signals.rank_norm([r[a] for r in rows]) for a in active}
    tw = sum(AXES[a][0] for a in active)   # renormalize weights over present axes
    for i, r in enumerate(rows):
        r["behavioral_score"] = sum(AXES[a][0] * ranks[a][i] for a in active) / tw
        for a in active:
            r[a + "_rank"] = round(ranks[a][i], 4)
        r.setdefault("scored_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
        r["active_axes"] = ",".join(active)
    signals.write_rows(path, rows)
    bs = [r["behavioral_score"] for r in rows]
    print(f"[behavioral] wrote {len(rows)} clips; score mean={st.mean(bs):.3f} "
          f"axes={active} (weights renormalized over present)", flush=True)
    if kept:
        print(f"[behavioral] {len(kept)} of them had no readable labels this time and keep the axis values of an "
              "earlier run", flush=True)

    # optional self-validation vs OOD labels + conflict baseline
    if os.path.exists("/tmp/conf/clips.txt"):
        lab = {c: int(o) for c, o in (l.strip().split(",") for l in open("/tmp/conf/clips.txt") if l.strip())}
        ev = [(r["behavioral_score"], lab[r["clip_id"]]) for r in rows if r["clip_id"] in lab]
        if ev:
            pos = [v for v, o in ev if o]; neg = [v for v, o in ev if not o]
            al = sorted(ev, key=lambda p: p[0]); rs = sum(i + 1 for i, p in enumerate(al) if p[1])
            auc = (rs - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))
            print(f"[behavioral] self-check OOD AUC = {auc:.3f} (N={len(ev)}; conflict baseline ~0.65)", flush=True)
    signals.end(failed, "behavioral")


if __name__ == "__main__":
    main(sys.argv[1:])
