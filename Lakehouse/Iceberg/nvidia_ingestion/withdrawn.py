"""Clips that must not be read any more.

Two lists, both CSV files with a ``clip_id`` column:

* ``withdrawn_clips.csv`` next to this module: clips that are not part of the
  published dataset any more. The file is tracked, so the exclusion holds even
  while the local copy of the metadata is older than a removal, and for tools that
  work from a cached file listing while the dataset is not mounted. Two kinds of
  rows:

  - with a ``release``: removals the publisher announced. Each row names the
    release note ("Version History" of the nvidia/PhysicalAI-Autonomous-Vehicles
    dataset card, read 2026-12-22).
  - without a ``release``: 781 clips that have files in the local subset but are
    in no tagged release. The first download carried an index of 310,895 clips.
    The dataset card states 306,152 clips at the tags 25.10 and 26.03, where
    ``clip_index.parquet`` is the same size (11,132,300 bytes; both read on the
    Hub 2026-12-23), and nothing announces the difference of 4,743. The 781 are
    those of the 4,743 with front-wide video in the 340 local chunks, from a
    comparison of the Bronze ``Clip`` builds of 2026-04-28 (310,895 clips) and
    2026-06-22 (306,152) that the repository owner supplied on 2026-12-23.
* ``<dataset root>/.withdrawn/*.csv``: written by ``audit_local_copy``. The clips
  that have files in the local copy but no entry in its ``clip_index.parquet``.

Silver applies the tracked list through the quality report (check ``index``). The
runners that read files directly (planning, BEVFusion, sky brightness, camera
perception, the evaluation adapter) never see the catalog, so they call
:func:`drop_withdrawn` or :func:`withdrawn_clip_ids` instead. The extraction scripts
(extract_zips.sh, extract_remaining.sh) do not unpack the files of these clips; they
get the ids from the command line, one per line. A tab and ``local`` follow the id of a
clip that only the lists under ``.withdrawn`` name: the scripts keep a zip that holds
files of such a clip, because a local list can be wrong (an audit with an index older
than the archives puts good clips on it)::

    python3 nvidia_ingestion/withdrawn.py [DATASET_ROOT]

Plain Python on purpose: no pyspark and no pyarrow, so any host-side script can
import it.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

TRACKED_LIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "withdrawn_clips.csv")
LOCAL_DIR = ".withdrawn"


def read_clip_list(path: str) -> Dict[str, Dict[str, str]]:
    """clip_id -> row of one list file. The file must have a ``clip_id`` column."""
    with open(path, newline="") as handle:
        reader = csv.DictReader(handle)
        if "clip_id" not in (reader.fieldnames or []):
            raise ValueError(f"{path}: no clip_id column")
        return {row["clip_id"].strip(): row for row in reader if (row["clip_id"] or "").strip()}


def tracked_withdrawn() -> Dict[str, Dict[str, str]]:
    """The clips on the tracked list, with the release that announced the removal
    (empty when none did) and the reason."""
    return read_clip_list(TRACKED_LIST)


def local_withdrawn(root: Optional[str]) -> Set[str]:
    """Clip ids listed under ``<root>/.withdrawn``; empty when there is no such directory.
    One that is there but cannot be read is an error, not an empty list."""
    ids: Set[str] = set()
    if not root:
        return ids
    directory = os.path.join(root, LOCAL_DIR)
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return ids
    for name in names:
        if name.endswith(".csv") and not name.startswith("."):
            ids.update(read_clip_list(os.path.join(directory, name)))
    return ids


def withdrawn_clip_ids(root: Optional[str] = None, extra_lists: Iterable[str] = ()) -> Set[str]:
    """Every clip id that must be skipped: the tracked list, the lists under
    ``<root>/.withdrawn``, and any further list files given explicitly."""
    ids = set(tracked_withdrawn()) | local_withdrawn(root)
    for path in extra_lists:
        ids.update(read_clip_list(path))
    return ids


def drop_withdrawn(clip_ids: Iterable[str], root: Optional[str] = None, label: str = "",
                   extra_lists: Iterable[str] = ()) -> List[str]:
    """`clip_ids` without the withdrawn ones, in the same order. Says how many it dropped."""
    blocked = withdrawn_clip_ids(root, extra_lists)
    clip_ids = list(clip_ids)
    kept = [c for c in clip_ids if c not in blocked]
    if len(kept) != len(clip_ids):
        print(f"[{label or 'withdrawn'}] skipping {len(clip_ids) - len(kept)} clip(s) that were "
              "withdrawn upstream or are not in the local clip index", flush=True)
    return kept


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print the ids of the clips that must not be read, one per line, with a tab "
                    "and 'local' behind those that are not on the tracked list.")
    parser.add_argument("root", nargs="?",
                        help="dataset root, or a directory below it: the lists in the dataset's "
                             ".withdrawn directory are read as well as the tracked list")
    args = parser.parse_args(argv)
    if args.root and not os.path.isdir(args.root):
        parser.error(f"{args.root} is not a directory")
    tracked = set(tracked_withdrawn())
    local: Set[str] = set()
    if args.root:
        # An extraction can be limited to one sensor; the lists are then further up.
        for path in (Path(os.path.abspath(args.root)), Path(args.root).resolve()):
            for directory in (path, *path.parents):
                local |= local_withdrawn(str(directory))
    for clip_id in sorted(tracked | local):
        print(clip_id if clip_id in tracked else f"{clip_id}\tlocal")
    print(f"[withdrawn] {len(tracked | local):,} clip(s): {len(tracked):,} on the tracked list, "
          f"{len(local - tracked):,} more on the lists of the local copy", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
