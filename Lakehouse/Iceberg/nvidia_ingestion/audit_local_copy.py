"""Check the local copy of the dataset against its own clip index.

The local copy was downloaded over more than one release, and a release can remove
clips. The files of a removed clip stay on disk until somebody deletes them, and
nothing in the pipeline looked for them. This tool finds every clip that has files
under the dataset root but

  * is a removal the publisher announced (withdrawn_clips.csv, rows with a release),
  * has no row in <root>/clip_index.parquet, or
  * is on the tracked list as part of no tagged release while the local index still
    lists it (the index of this copy is then older than the tagged releases),

reports how many files and bytes each sensor directory holds for those clips, and
writes their ids to <root>/.withdrawn/not_in_index.csv. The runners that read files
directly skip the clips on that list (see withdrawn.py), and the extraction scripts do
not unpack their files; they keep an archive with files of clips that are on this list
and not on the tracked one. No data file is touched unless --apply is given.

    python -m nvidia_ingestion.audit_local_copy                      # report and list
    python -m nvidia_ingestion.audit_local_copy --apply quarantine   # move the files aside
    python -m nvidia_ingestion.audit_local_copy --apply delete       # remove them

Quarantined files go to <root>/.quarantine/<same relative path>; moving them back
undoes it. Members of .zip archives are reported but never changed: re-download
those archives from the current release. Bronze tables register files by path, so
after --apply run the Bronze stage again, then Silver.

An audit that could not read every directory and archive says which ones and exits with
code 1. It then adds what it found to the list, and the clips that an earlier audit put
there stay.

The index can also be the one that is wrong, or older than the files. That is likely when
more than --max-fraction of the clips on disk would be flagged, or when the index knows
no clip of a whole chunk (in the archives and directories of all sensors). The audit then
changes nothing, does not write the list either, and exits with code 2, unless --force is
given.

Needs pyarrow (to read the index); no Spark.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import zipfile
from collections import defaultdict
from typing import Dict, Iterator, List, Optional, Set, Tuple

from .withdrawn import LOCAL_DIR, read_clip_list, tracked_withdrawn

QUARANTINE_DIR = ".quarantine"
LIST_NAME = "not_in_index.csv"
LIST_COLUMNS = ("clip_id", "reason", "files", "bytes", "archive_members", "tracked")
CLIP_FILE = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.")
CHUNK = re.compile(r"chunk_\d+")           # the same clips in every sensor's archives
METADATA_FILES = ("data_collection.parquet", "feature_presence.parquet", "sensor_presence.parquet")

WITHDRAWN = "withdrawn_upstream"           # tracked list, with the release that announced it
NOT_INDEXED = "not_in_clip_index"
UNTAGGED = "not_in_tagged_release"         # tracked list without a release; still in the local index


def default_root() -> str:
    """NFS_ROOT (the knob of the host-side runners), else the pipeline's configured source."""
    from .config import NvidiaPipelineConfig

    return os.environ.get("NFS_ROOT") or NvidiaPipelineConfig().nvidia.source_path


def load_index(root: str) -> Dict[str, object]:
    """Clip ids of clip_index.parquet, the ones it marks invalid, and the ids of each
    metadata file that is present."""
    import pyarrow.parquet as pq

    path = os.path.join(root, "clip_index.parquet")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"{path} not found: cannot tell which clips belong to the dataset")
    table = pq.read_table(path)
    if "clip_id" not in table.column_names:
        raise ValueError(f"{path} has no clip_id column (columns: {table.column_names})")
    ids = table.column("clip_id").to_pylist()
    invalid: Set[str] = set()
    if "clip_is_valid" in table.column_names:
        invalid = {c for c, ok in zip(ids, table.column("clip_is_valid").to_pylist()) if ok is False}
    metadata: Dict[str, Set[str]] = {}
    for name in METADATA_FILES:
        meta = os.path.join(root, "metadata", name)
        if os.path.isfile(meta):
            metadata[name] = set(pq.read_table(meta, columns=["clip_id"]).column("clip_id").to_pylist())
    return {"path": path, "clips": set(ids), "invalid": invalid, "metadata": metadata}


def _group_of(rel_dir: str) -> str:
    """First two directories of a path below the root: 'camera/camera_front_wide_120fov'."""
    parts = [p for p in rel_dir.split(os.sep) if p and p != "."]
    return "/".join(parts[:2]) if parts else "."


def walk_clip_files(root: str, unchecked: Optional[List[str]] = None
                    ) -> Iterator[Tuple[str, str, Optional[str]]]:
    """Every file below `root` that belongs to one clip, as (relative path, clip_id,
    archive). For a member of a zip archive, `archive` is the archive's relative path
    and the first item is the member name. Hidden directories (the runners' outputs,
    the quarantine) and directory symlinks are not entered.

    A directory or archive that cannot be read is left out, with a warning, and added to
    `unchecked`. So is an empty directory at the first two levels (camera/<sensor>): it
    looks like a disk that is not mounted."""
    def leave_out(path: str, why: object) -> None:
        note = f"{os.path.relpath(path, root)}: {why}"
        print(f"  [WARN] not checked: {note}", file=sys.stderr)
        if unchecked is not None:
            unchecked.append(note)

    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError as exc:
            leave_out(current, exc.strerror or exc)
            continue
        if not entries and os.path.relpath(current, root).count(os.sep) < 2:
            leave_out(current, "empty (not mounted?)")
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
                continue
            rel = os.path.relpath(entry.path, root)
            match = CLIP_FILE.match(entry.name)
            if match:
                yield rel, match.group(1), None
            elif entry.name.endswith(".zip"):
                try:
                    with zipfile.ZipFile(entry.path) as archive:
                        names = archive.namelist()
                except (OSError, zipfile.BadZipFile) as exc:
                    leave_out(entry.path, exc)
                    continue
                for name in names:
                    inner = CLIP_FILE.match(os.path.basename(name))
                    if inner:
                        yield name, inner.group(1), rel


def audit(root: str) -> Dict[str, object]:
    """Compare the files below `root` with the clip index. Reads only."""
    index = load_index(root)
    in_index: Set[str] = index["clips"]  # type: ignore[assignment]
    withdrawn = tracked_withdrawn()

    groups: Dict[str, Dict[str, object]] = defaultdict(
        lambda: {"files": 0, "clips": set(), "flagged_files": 0, "flagged_bytes": 0,
                 "flagged_clips": set(), "flagged_members": 0})
    present: Set[str] = set()
    flagged: Dict[str, Dict[str, object]] = {}
    loose: List[Tuple[str, str]] = []          # (relative path, clip_id) to move or delete
    archives: Dict[str, int] = defaultdict(int)  # archive -> flagged members
    chunks: Dict[str, bool] = {}               # chunk -> does the index know any of its clips?
    unchecked: List[str] = []                  # what could not be read

    for rel, clip_id, archive in walk_clip_files(root, unchecked):
        group = groups[_group_of(os.path.dirname(archive or rel))]
        group["files"] += 1
        group["clips"].add(clip_id)
        present.add(clip_id)
        # The index of this copy is checked for every clip, also for those on the tracked
        # list: that list only covers what somebody has already found.
        listed = withdrawn.get(clip_id)
        chunk = CHUNK.search(archive or os.path.dirname(rel))
        if chunk and listed is None:           # a clip on the tracked list says nothing about the index
            chunks[chunk.group()] = chunks.get(chunk.group(), False) or clip_id in in_index
        if listed is not None and (listed.get("release") or "").strip():
            reason = WITHDRAWN
        elif clip_id not in in_index:
            reason = NOT_INDEXED
        elif listed is not None:
            reason = UNTAGGED
        else:
            continue
        record = flagged.setdefault(clip_id, {"reason": reason, "tracked": listed is not None,
                                              "files": 0, "bytes": 0, "archive_members": 0})
        group["flagged_clips"].add(clip_id)
        if archive:
            record["archive_members"] += 1
            group["flagged_members"] += 1
            archives[archive] += 1
            continue
        try:
            size = os.path.getsize(os.path.join(root, rel))
        except OSError:
            size = 0
        record["files"] += 1
        record["bytes"] += size
        group["flagged_files"] += 1
        group["flagged_bytes"] += size
        loose.append((rel, clip_id))

    if not present:
        unchecked.append(f"{root}: no file of any clip (are its directories mounted?)")
    # A clip that was flagged earlier and not seen now may be in a place that could not be
    # read. It stays flagged, unless the index lists it by now.
    earlier = {c: row for c, row in earlier_list(root).items()
               if c not in flagged and (c not in in_index or c in withdrawn)} if unchecked else {}
    kept = present - set(flagged)
    gaps = {name: len(kept - ids) for name, ids in index["metadata"].items()}  # type: ignore[union-attr]
    return {
        "root": root,
        "index_path": index["path"],
        "index_clips": len(in_index),
        "metadata_clips": {n: len(s) for n, s in index["metadata"].items()},  # type: ignore[union-attr]
        "clips_on_disk": len(present),
        "flagged": flagged,
        "loose_files": loose,
        "archives": dict(archives),
        "unknown_chunks": sorted(chunk for chunk, known in chunks.items() if not known),
        "unchecked": unchecked,
        "earlier": earlier,
        "invalid_on_disk": len(kept & index["invalid"]),  # type: ignore[operator]
        "metadata_gaps": gaps,
        "groups": {
            name: {"files": g["files"], "clips": len(g["clips"]),
                   "flagged_files": g["flagged_files"], "flagged_bytes": g["flagged_bytes"],
                   "flagged_clips": len(g["flagged_clips"]), "flagged_members": g["flagged_members"]}
            for name, g in sorted(groups.items())
        },
    }


def earlier_list(root: str) -> Dict[str, Dict[str, str]]:
    """clip_id -> row of the list that an earlier audit wrote; empty when there is none."""
    try:
        return read_clip_list(os.path.join(root, LOCAL_DIR, LIST_NAME))
    except FileNotFoundError:
        return {}


def write_list(root: str, flagged: Dict[str, Dict[str, object]],
               earlier: Optional[Dict[str, Dict[str, str]]] = None) -> str:
    """Write the ids of the flagged clips where the runners look for them. An audit
    that finds nothing still rewrites the file, so an old list does not linger. `earlier`:
    rows of the old list that an incomplete audit could not check again, and keeps."""
    rows = {clip_id: [row.get(name) or "" for name in LIST_COLUMNS[1:]]
            for clip_id, row in (earlier or {}).items()}
    rows.update({clip_id: [rec["reason"], rec["files"], rec["bytes"], rec["archive_members"],
                           "yes" if rec["tracked"] else "no"] for clip_id, rec in flagged.items()})
    directory = os.path.join(root, LOCAL_DIR)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, LIST_NAME)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(LIST_COLUMNS)
        for clip_id in sorted(rows):
            writer.writerow([clip_id, *rows[clip_id]])
    os.replace(tmp, path)
    return path


def apply_changes(root: str, loose: List[Tuple[str, str]], mode: str) -> Tuple[int, int]:
    """Move the listed files to the quarantine, or delete them. Returns (done, failed)."""
    done = failed = 0
    for rel, _clip in loose:
        source = os.path.join(root, rel)
        try:
            if mode == "delete":
                os.remove(source)
            else:
                target = os.path.join(root, QUARANTINE_DIR, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.replace(source, target)
            done += 1
        except OSError as exc:
            failed += 1
            print(f"  [FAIL] {rel}: {exc}", file=sys.stderr)
    return done, failed


def _gib(n: int) -> str:
    return f"{n / 2**30:,.1f} GiB"


def print_report(report: Dict[str, object]) -> None:
    flagged: Dict[str, Dict[str, object]] = report["flagged"]  # type: ignore[assignment]
    by_reason: Dict[str, int] = defaultdict(int)
    for rec in flagged.values():
        by_reason[str(rec["reason"])] += 1
    print(f"Dataset root : {report['root']}")
    print(f"Clip index   : {report['index_clips']:,} clips ({report['index_path']})")
    for name, count in report["metadata_clips"].items():  # type: ignore[union-attr]
        print(f"  metadata/{name}: {count:,} clips")
    print(f"Clips on disk: {report['clips_on_disk']:,}")
    known = sum(1 for rec in flagged.values() if rec["reason"] == NOT_INDEXED and rec["tracked"])
    print(f"  withdrawn upstream (announced), still on disk : {by_reason[WITHDRAWN]:,}")
    print(f"  on disk, not in the clip index                : {by_reason[NOT_INDEXED]:,} "
          f"({known:,} on the tracked list, {by_reason[NOT_INDEXED] - known:,} not yet)")
    if by_reason[UNTAGGED]:
        print(f"  in the clip index, but in no tagged release   : {by_reason[UNTAGGED]:,} "
              "(the index of this copy is older than the tagged releases)")
    if report["invalid_on_disk"]:
        print(f"  in the index with clip_is_valid=false (left alone): {report['invalid_on_disk']:,}")
    for name, missing in report["metadata_gaps"].items():  # type: ignore[union-attr]
        if missing:
            print(f"  in the index but no row in metadata/{name} (left alone): {missing:,}")
    print()
    print(f"{'directory':<44}{'clip files':>12}{'clips':>9}{'flagged files':>15}"
          f"{'flagged clips':>15}{'size':>13}{'in zips':>9}")
    total_files = total_bytes = 0
    for name, g in report["groups"].items():  # type: ignore[union-attr]
        total_files += g["flagged_files"]
        total_bytes += g["flagged_bytes"]
        print(f"{name:<44}{g['files']:>12,}{g['clips']:>9,}{g['flagged_files']:>15,}"
              f"{g['flagged_clips']:>15,}{_gib(g['flagged_bytes']):>13}{g['flagged_members']:>9,}")
    print(f"{'total':<44}{'':>12}{'':>9}{total_files:>15,}{len(flagged):>15,}{_gib(total_bytes):>13}")
    archives: Dict[str, int] = report["archives"]  # type: ignore[assignment]
    if archives:
        print(f"\n{sum(archives.values()):,} members of {len(archives):,} zip archive(s) belong to "
              "flagged clips. Archives are not modified; re-download them from the current release:")
        for name in sorted(archives)[:20]:
            print(f"  {name}: {archives[name]:,}")
        if len(archives) > 20:
            print(f"  ... and {len(archives) - 20:,} more")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default=default_root(), help="dataset root (default: %(default)s)")
    parser.add_argument("--apply", choices=["quarantine", "delete"],
                        help="move the flagged files to <root>/.quarantine, or delete them")
    parser.add_argument("--max-fraction", type=float, default=0.10,
                        help="change nothing and write no list when more than this share of the "
                             "clips on disk is flagged, which points at a wrong index rather than "
                             "at removals (default: %(default)s)")
    parser.add_argument("--force", action="store_true",
                        help="go on even above --max-fraction, or when the index knows no clip of "
                             "a whole chunk")
    parser.add_argument("--no-list", action="store_true",
                        help="do not write <root>/.withdrawn/not_in_index.csv")
    parser.add_argument("--json", help="also write the report to this file")
    args = parser.parse_args(argv)

    report = audit(args.root)
    print_report(report)
    flagged: Dict[str, Dict[str, object]] = report["flagged"]  # type: ignore[assignment]
    loose: List[Tuple[str, str]] = report["loose_files"]  # type: ignore[assignment]
    unchecked: List[str] = report["unchecked"]  # type: ignore[assignment]
    earlier: Dict[str, Dict[str, str]] = report["earlier"]  # type: ignore[assignment]
    unknown: List[str] = report["unknown_chunks"]  # type: ignore[assignment]

    share = len(flagged) / max(int(report["clips_on_disk"]), 1)  # type: ignore[call-overload]
    doubts = []
    if share > args.max_fraction:
        doubts.append(f"{share:.1%} of the clips on disk are flagged, more than --max-fraction "
                      f"{args.max_fraction:.0%}")
    if unknown:
        doubts.append(f"the index knows no clip of {len(unknown):,} chunk(s) on disk "
                      f"({', '.join(unknown[:3])}{', ...' if len(unknown) > 3 else ''}), so it is probably "
                      "older than they are")
    refused = bool(doubts) and not args.force and bool(args.apply or not args.no_list)
    if not args.no_list and not refused:
        path = write_list(args.root, flagged, earlier)
        print(f"\nWrote {len(flagged) + len(earlier):,} clip id(s) to {path}")
    if args.json:
        with open(args.json, "w") as handle:
            json.dump({k: v for k, v in report.items() if k != "loose_files"}, handle, indent=1)
    if unchecked:
        print(f"\nThis audit is INCOMPLETE. {len(unchecked):,} place(s) could not be checked:", file=sys.stderr)
        for note in unchecked[:20]:
            print(f"  {note}", file=sys.stderr)
        if len(unchecked) > 20:
            print(f"  ... and {len(unchecked) - 20:,} more", file=sys.stderr)
        print(f"{len(earlier):,} clip(s) that an earlier audit flagged were not found again; they stay on the "
              "list. Mount or repair these places (or remove a directory that is empty on purpose) and run "
              "the audit again.", file=sys.stderr)

    if refused:
        print(f"\nRefusing to {args.apply or 'write the list'}: {'; '.join(doubts)}. No file was changed, and "
              f"{os.path.join(args.root, LOCAL_DIR, LIST_NAME)} is as it was: programs skip the clips on that list, "
              f"and the extraction scripts do not unpack them. Check that {report['index_path']} is the index of "
              "the release that this copy was downloaded from, or pass --force.", file=sys.stderr)
        return 2
    if not args.apply:
        if loose:
            print(f"\nNothing was changed. {len(loose):,} file(s) can be moved aside with "
                  "--apply quarantine or removed with --apply delete.")
        return 1 if unchecked else 0

    done, failed = apply_changes(args.root, loose, args.apply)
    verb = "deleted" if args.apply == "delete" else f"moved to {os.path.join(args.root, QUARANTINE_DIR)}"
    print(f"\n{done:,} file(s) {verb}; {failed:,} failed.")
    print("Bronze tables register files by path: run the Bronze stage again, then Silver.")
    return 1 if failed or unchecked else 0


if __name__ == "__main__":
    sys.exit(main())
