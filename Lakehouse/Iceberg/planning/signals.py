"""What the programs that write Gold's signals have in common: the dataset they read, and the file they keep.

    python3 planning/conflict_runner.py                                              # NVIDIA's dataset
    python3 planning/conflict_runner.py --dataset synthetic --root /tmp/synthetic    # any other with an adapter

A signal says in one respect how hard a clip is: one row per clip, in a Parquet file below the dataset's folder. The
programs know no dataset. They get everything from its adapter (evaluation/adapters.py), which needs nothing for this
beyond what the evaluation asks of it (scenario.DatasetAdapter). An adapter that has a quicker way than to open one
clip after the other offers `boxes()` or `front_videos()`.
"""
import argparse
import functools
import math
import os
import sys
import time

import pyarrow as pa
import pyarrow.parquet as pq

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _folder in (_REPO, os.path.join(_REPO, "evaluation")):      # whose modules import each other by their bare names
    if _folder not in sys.path:
        sys.path.append(_folder)


def arguments(about):
    """The options that all these programs have."""
    from adapters import ADAPTERS

    parser = argparse.ArgumentParser(description=about, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dataset", default="nvidia", choices=sorted(ADAPTERS), help="its adapter (%(default)s)")
    parser.add_argument("--root", default=os.environ.get("NFS_ROOT") or None,
                        help="the dataset's folder, in which its signal files are kept as well "
                             "(NFS_ROOT; without either, the one that the adapter knows)")
    return parser


def open_dataset(name, root=None):
    """The adapter of a dataset. Its `root` is where the signal files are."""
    from adapters import get_adapter

    adapter = get_adapter(name, **({"root": root} if root else {}))
    if not getattr(adapter, "root", None):
        sys.exit(f"{adapter.name} has no folder of its own: --root has to name one for its signal files")
    return adapter


def withdrawn(adapter):
    """Clips that must not be read any more and have no row either."""
    return getattr(adapter, "blocked", frozenset)()


# ── what is read ─────────────────────────────────────────────────────────────────────────

def from_vehicle(pose, x, y):
    """A place in the world as seen from an ego pose: metres ahead of it, and to its left."""
    c, s, dx, dy = math.cos(pose.yaw), math.sin(pose.yaw), x - pose.x, y - pose.y
    return c * dx + s * dy, c * dy - s * dx


def seen_from_vehicle(sc):
    """The boxes of a scenario.Scenario as columns: when (t), of whom (track), of which class (cls), and where, in
    metres ahead of the place of the ego pose (x) and to the left of it (y)."""
    columns = {"t": [], "track": [], "x": [], "y": [], "cls": []}
    for track, boxes in sc.agents.items():
        for b in boxes:
            x, y = from_vehicle(sc.ego_at(b.t_us), b.x, b.y)
            for name, value in (("t", b.t_us), ("track", track), ("x", x), ("y", y), ("cls", b.label)):
                columns[name].append(value)
    return columns


def boxes(adapter, fields):
    """(clip id, its boxes) for every clip of the dataset, the boxes as columns with those of the names in
    seen_from_vehicle() that are in `fields`. In place of the boxes comes None for a clip that was withdrawn, and the
    exception for one that cannot be read. An adapter that reads many clips from one file can give that file's name
    with the exception."""
    if hasattr(adapter, "boxes"):
        yield from adapter.boxes(fields)
        return
    blocked = withdrawn(adapter)
    for clip_id in adapter.list_clips():
        try:
            sc = None if clip_id in blocked else adapter.load(clip_id)
            if sc is None and clip_id not in blocked:
                raise LookupError("the dataset has no ego motion for it")
            if sc is not None and sc.actors_missing:
                raise LookupError(sc.actors_missing)
            found = sc and {name: values for name, values in seen_from_vehicle(sc).items() if name in fields}
        except Exception as error:
            found = error
        yield clip_id, found


def pictures(adapter, clip_id, parts):
    """The images of the front camera at these parts of a clip, 0 for its first and 1 for its last one. As OpenCV has
    them: height x width x (blue, green, red)."""
    import numpy as np

    sc = adapter.load(clip_id)
    span = sc.sensor_span_us() if sc is not None and sc.sensor_factory is not None else None
    if span is None:
        raise LookupError("the dataset has no images for it")
    first, last = span
    images = sc.sensor_factory(clip_id, last).frames(adapter.front_camera, [first + round(p * (last - first)) for p in parts])
    return [np.ascontiguousarray(image[:, :, ::-1]) for image in images]


def footage(adapter):
    """{clip id: what the front camera recorded}: the path of a video file, or a function that takes a list of parts
    of the clip (see pictures) and returns the images."""
    if not getattr(adapter, "front_camera", None):
        sys.exit(f"{adapter.name} has no camera that looks ahead (its adapter names none as `front_camera`)")
    if hasattr(adapter, "front_videos"):
        try:
            return adapter.front_videos()
        except FileNotFoundError as error:
            sys.exit(f"{error}: nothing was measured or written")
    return {clip_id: functools.partial(pictures, adapter, clip_id) for clip_id in adapter.list_clips()}


# ── what is kept ─────────────────────────────────────────────────────────────────────────

def score(adapter, fields, rule, who):
    """(rows, names of what could not be read): `rule` turns the boxes of a clip into the columns of its row."""
    rows, failed, skipped, start = [], [], 0, time.time()
    try:
        for name, found in boxes(adapter, fields):
            if found is None:
                skipped += 1
                continue
            try:
                if isinstance(found, Exception):
                    raise found
                rows.append({"clip_id": name, **rule(found)})
            except Exception as error:
                failed.append(name)
                print(f"  [WARN] {name}: {str(error) or type(error).__name__}", flush=True)
                continue
            if len(rows) % 1000 == 0:
                print(f"[{who}] {len(rows)} clips ({len(rows) / (time.time() - start):.0f} clips/s)", flush=True)
    except FileNotFoundError as error:                          # the dataset is not there
        sys.exit(f"[{who}] {error}: nothing was scored or written")
    if skipped:
        print(f"[{who}] skipped {skipped} clip(s) withdrawn upstream or not in the local clip index", flush=True)
    return rows, failed


def read_stored(path, who, columns=("clip_id",)):
    """clip id -> row of an earlier run; empty without a file, or for one without rows."""
    if not os.path.exists(path):
        return {}
    try:
        table = pq.read_table(path)
        if table.num_rows:
            table.select(list(columns))                         # KeyError: it is another kind of file
        return {row["clip_id"]: row for row in table.to_pylist()}
    except Exception as error:
        sys.exit(f"[{who}] cannot read the earlier scores in {path} ({type(error).__name__}: {error}). "
                 "Nothing was scored; move the file away to start without them.")


def kept(stored, rows, adapter):
    """The rows of an earlier run whose clips have no new one. Those of withdrawn clips are not kept."""
    gone = {row["clip_id"] for row in rows} | withdrawn(adapter)
    return [row for clip_id, row in stored.items() if clip_id not in gone]


def write_rows(path, rows, schema=None):
    """Replace the file in one step, so that a full disk or Ctrl-C leaves the old one. The temporary name does not end
    in .parquet: readers take every Parquet file of the folder."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    try:
        pq.write_table(pa.Table.from_pylist(rows, schema=schema), tmp)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def rank_norm(values):
    """Ranks from 0 to 1. Equal values share the mean of their ranks, so that the result does not depend on the order
    in which the clips were read."""
    n = len(values)
    ranks = [0.0] * n
    if n < 2:
        return ranks
    order = sorted(range(n), key=lambda i: values[i])
    i = 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2.0 / (n - 1)
        i = j + 1
    return ranks


def end(failed, who):
    """Exit code 1 and names, if there was something that could not be read."""
    if failed:
        sys.exit(f"[{who}] {len(failed)} clip(s) or label file(s) could not be read (reasons above): "
                 + ", ".join(failed[:20]) + (", ..." if len(failed) > 20 else ""))
    print(f">>> {who.upper()} RUNNER DONE", flush=True)
