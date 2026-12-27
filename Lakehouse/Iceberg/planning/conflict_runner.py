#!/usr/bin/env python3
"""Traffic conflict, one of Gold's signals: how much traffic is close ahead of the vehicle, and when most. GPU-free.

For every clip it adds up 1 / (1 + distance) over everybody in the zone ahead (less than 40 m ahead of the vehicle and
less than 8 m to either side) at three moments of the clip, and takes the mean. Boxes come one track at a time and not
in frames, so at each moment every track counts with its box that is closest in time, if that is within 0.1 s. The
score is the rank of that load among all clips, from 0 to 1. Of the variants that were compared, this simple one
agreed best with the clips that NVIDIA lists as out of distribution (AUC about 0.65).

Writes <root>/.conflict/conflict_shard_00_of_01.parquet:
  clip_id, conflict_load, conflict_score   read by nvidia_ingestion/edge_case_scorer.py
  scored_at
  peak_us, peak_load   the moment with the highest load, on the clock of the clip, looked at every 0.1 s, and the load
                       then. A test of a policy starts shortly before it. The zone is wider than the lane, so on a road
                       with two directions it can be the moment at which somebody comes the other way. No moment if
                       nobody was ever ahead, or if the row is from before this column

A clip whose labels cannot be read, or are not there, keeps the row of an earlier run (its scored_at tells which). The
scores are ranks and are computed again over all rows. With unreadable labels the run ends with exit code 1 and names
them; without any labels, or if nothing can be scored, the file stays as it is.

It runs on every dataset with an adapter (signals.py).
"""
import math, os, statistics as st, sys, time
import pyarrow as pa

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from planning import signals  # noqa: E402

FRACS = [0.3, 0.5, 0.7]
WIN = 100_000  # 0.1 s
STEP = 100_000  # between two moments at which the highest load is looked for
FILE = ".conflict/conflict_shard_00_of_01.parquet"
SCHEMA = pa.schema([("clip_id", pa.string()), ("conflict_load", pa.float64()), ("conflict_score", pa.float64()),
                    ("scored_at", pa.string()), ("peak_us", pa.int64()), ("peak_load", pa.float64())])


def share(x, y):
    """What somebody at this place adds to the load."""
    return 1.0 / (1.0 + math.hypot(x, y)) if 0 < x < 40 and abs(y) < 8 else 0.0


def clip_load(d):
    """The load, averaged over three moments of the clip."""
    ts = d["t"]
    if not ts:
        return 0.0
    tracks = {}
    for i, track in enumerate(d["track"]):
        tracks.setdefault(track, []).append(i)
    tmin, tmax = min(ts), max(ts)
    loads = []
    for fr in FRACS:
        T = tmin + fr * (tmax - tmin)
        load = 0.0
        for ids in tracks.values():
            j = min(ids, key=lambda i: abs(ts[i] - T))
            if abs(ts[j] - T) <= WIN:
                load += share(d["x"][j], d["y"][j])
        loads.append(load)
    return st.mean(loads)


def busiest(d):
    """(when, load) of the moment with the highest load, of several such moments the first. (None, 0.0) if nobody was
    ever in the zone ahead."""
    tracks = {}
    for i, track in enumerate(d["track"]):
        tracks.setdefault(track, {}).setdefault(int(d["t"][i]), i)
    if not tracks:
        return None, 0.0
    start = min(map(min, tracks.values()))
    loads = [0.0] * ((max(map(max, tracks.values())) - start) // STEP + 1)
    for box_at in tracks.values():
        times = sorted(box_at)
        for k, t in enumerate(times):
            added = share(d["x"][box_at[t]], d["y"][box_at[t]])
            if not added:
                continue
            # From when to when this is the box of the track that is closest in time: up to half way to the ones
            # before and after it. In the middle between two, the earlier one counts.
            first, last = t - WIN, t + WIN
            if k > 0:
                first = max(first, (times[k - 1] + t) // 2 + 1)
            if k + 1 < len(times):
                last = min(last, (t + times[k + 1]) // 2)
            for n in range(max(0, -((start - first) // STEP)), min(len(loads) - 1, (last - start) // STEP) + 1):
                loads[n] += added
    highest = max(loads)
    if not highest:
        return None, 0.0
    n = next(n for n, load in enumerate(loads) if load > highest - 1e-9)      # sums differ in their last digits
    return start + n * STEP, loads[n]


def rule(d):
    when, highest = busiest(d)
    return {"conflict_load": clip_load(d), "peak_us": when, "peak_load": highest}


def main(argv=()):
    options = signals.arguments(__doc__).parse_args(argv)
    adapter = signals.open_dataset(options.dataset, options.root)
    path = os.path.join(adapter.root, FILE)
    stored = signals.read_stored(path, "conflict", ("clip_id", "conflict_load", "scored_at"))
    rows, failed = signals.score(adapter, ("t", "track", "x", "y"), rule, "conflict")
    if not rows:
        sys.exit(f"[conflict] no clip could be scored ({len(failed)} could not be read); {path} was not written.")
    # a clip that was not scored now keeps its earlier load, unless it was withdrawn
    kept = signals.kept(stored, rows, adapter)
    rows += [{key: row.get(key) for key in ("clip_id", "conflict_load", "scored_at", "peak_us", "peak_load")} for row in kept]

    # clips with the same load (all those with nobody ahead, for a start) share one score
    scored_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    for row, rank in zip(rows, signals.rank_norm([r["conflict_load"] for r in rows])):
        row["conflict_score"] = rank
        row.setdefault("scored_at", scored_at)
    signals.write_rows(path, rows, SCHEMA)
    ld = [r["conflict_load"] for r in rows]
    print(f"[conflict] wrote {len(rows)} clips; load mean={st.mean(ld):.3f} "
          f"max={max(ld):.2f} zero-frac={sum(1 for x in ld if x==0)/len(ld):.2f}", flush=True)
    if kept:
        print(f"[conflict] {len(kept)} of them had no readable labels this time and keep the load of an earlier run",
              flush=True)
    signals.end(failed, "conflict")


if __name__ == "__main__":
    main(sys.argv[1:])
