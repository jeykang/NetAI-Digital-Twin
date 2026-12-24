"""Redownload + re-extract lidar/radar zips lost to the extract_remaining.sh bug.

Streams through transfer_manifest.json: for each zip not yet present on NFS as
extracted files, download from HuggingFace to local /tmp staging, extract,
move extracted files to NFS at the manifest's dst path, delete the staged zip.

Safety:
  * Never deletes a zip until `mv` succeeds AND the files match the archive
  * Moves to a hidden name next to the target and renames at the end, so a move that
    stops halfway (disk full, Ctrl-C) never looks like a finished chunk
  * Skips entries that already have >1 KB files on NFS. If the download is still in the
    staging directory, an earlier run stopped before it was done with it: the files
    must then match the archive as well
  * Honours --max-gb ceiling (raw bytes downloaded this run)
  * Respects --modalities filter so radar-first runs don't touch lidar
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

REPO_ID = "nvidia/PhysicalAI-Autonomous-Vehicles"
MANIFEST = Path("/home/netai/jeykang/NetAI-Digital-Twin/Lakehouse/Iceberg/"
                "netai-e2e/nvidia-physicalai-av-subset/transfer_manifest.json")
SUBSET_ROOT = MANIFEST.parent
STAGING = Path("/tmp/hf_redownload")


def has_real_data(extract_dir: Path) -> bool:
    if not extract_dir.is_dir():
        return False
    try:
        for f in extract_dir.iterdir():
            if f.is_file() and f.stat().st_size > 1024:
                return True
    except OSError:
        return False
    return False


def hf_relpath(entry: dict) -> str:
    """Path inside the HF repo corresponds to zip location on NFS after
    /mnt/netai-e2e/nvidia-physicalai-av-subset/ prefix."""
    dst = Path(entry["dst"])
    parts = dst.parts
    idx = parts.index("nvidia-physicalai-av-subset")
    return "/".join(parts[idx+1:])


def nfs_dst(entry: dict) -> Path:
    """Translate manifest container path /mnt/netai-e2e/... to host SUBSET_ROOT."""
    return SUBSET_ROOT / hf_relpath(entry)


def staged_download(entry: dict) -> Path:
    """Where `hf download` puts the file of this entry."""
    return STAGING / "dl" / entry["sensor"] / hf_relpath(entry)


def matches_archive(directory: Path, archive: Path) -> bool:
    """Is every file of the archive in the directory, with the right size?"""
    try:
        with zipfile.ZipFile(archive) as z:
            return all((directory / m.filename).stat().st_size == m.file_size
                       for m in z.infolist() if not m.is_dir())
    except (OSError, zipfile.BadZipFile):
        return False


def is_complete(entry: dict) -> bool:
    """Are the files of this entry in the dataset? A download is removed from staging once
    its files are in place; one that is still there is compared with them."""
    target, downloaded = nfs_dst(entry), staged_download(entry)
    if target.suffix == ".zip":
        target = target.with_suffix("")
        return has_real_data(target) and (not downloaded.is_file() or matches_archive(target, downloaded))
    if not target.is_file() or target.stat().st_size <= 1024:
        return False
    return not downloaded.is_file() or downloaded.stat().st_size == target.stat().st_size


def move_to_hidden(staged: Path, target: Path) -> Path:
    """Move a staged file or directory next to `target`, under a hidden name that no
    reader takes for a chunk. The caller checks it and gives it its real name."""
    incoming = target.with_name(f".{target.name}.incoming")
    if incoming.is_dir():
        shutil.rmtree(incoming)         # shutil.move would put the staged directory INSIDE it
    try:
        shutil.move(str(staged), str(incoming))
    except OSError:
        if incoming.is_dir():
            shutil.rmtree(incoming, ignore_errors=True)
        else:
            incoming.unlink(missing_ok=True)
        raise
    return incoming


def process_one(entry: dict) -> tuple[str, str, int]:
    """Download → extract → move. Returns (status, zip_path, bytes).

    Most entries are zip files containing parquets; some (calibration) are
    bare parquets that ship as-is. Detected by the manifest entry's `dst`
    suffix: `.zip` → extract; `.parquet` → direct copy.
    """
    rel = hf_relpath(entry)
    dst_zip_on_nfs = nfs_dst(entry)
    is_zip = dst_zip_on_nfs.suffix == ".zip"

    if is_zip:
        extract_dir = dst_zip_on_nfs.with_suffix("")
    else:
        # Bare-file entry: target is the file path itself, "ready" check looks at file
        extract_dir = dst_zip_on_nfs

    if is_complete(entry):
        return ("SKIP", rel, 0)

    local_zip = STAGING / "zips" / rel
    local_extract = STAGING / "ex" / extract_dir.name
    local_zip.parent.mkdir(parents=True, exist_ok=True)
    if local_extract.exists():
        shutil.rmtree(local_extract, ignore_errors=True)

    # Download into a throwaway dir, let hf resolve to blob cache, then hardlink/move
    t0 = time.time()
    proc = subprocess.run(
        ["hf", "download", REPO_ID, rel,
         "--repo-type", "dataset",
         "--local-dir", str(STAGING / "dl" / entry["sensor"])],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return ("DL_FAIL", rel, 0)
    downloaded = staged_download(entry)
    if not downloaded.exists():
        return ("DL_MISSING", rel, 0)
    dl_bytes = downloaded.stat().st_size

    # Bare-file path: just place the file at the destination, no extraction.
    if not is_zip:
        extract_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            incoming = move_to_hidden(downloaded, extract_dir)
            if incoming.stat().st_size != dl_bytes:
                return ("VERIFY_FAIL:size mismatch", rel, dl_bytes)
            os.replace(incoming, extract_dir)
        except OSError as e:
            return (f"MV_FAIL:{e}", rel, dl_bytes)
        try:
            downloaded.parent.rmdir()
        except OSError:
            pass
        return ("OK", rel, dl_bytes)

    # Zip path: extract locally
    local_extract.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(downloaded) as z:
            z.extractall(local_extract)
    except Exception as e:
        return (f"UNZIP_FAIL:{e}", rel, dl_bytes)

    # What is in the directory now (0-byte files, or a part of the chunk) gets replaced.
    # Files that the archive does not have would be lost: leave such a directory alone.
    if extract_dir.is_dir():
        for old in extract_dir.rglob("*"):
            if old.is_file() and old.stat().st_size and not (local_extract / old.relative_to(extract_dir)).exists():
                return (f"NOT_IN_ARCHIVE:{old.name}", rel, dl_bytes)

    # Move to NFS, verify, and only then give it the name of the chunk
    extract_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        incoming = move_to_hidden(local_extract, extract_dir)
        if not matches_archive(incoming, downloaded):
            return ("VERIFY_FAIL:files differ from the archive", rel, dl_bytes)
        if extract_dir.exists():
            shutil.rmtree(extract_dir)
        os.replace(incoming, extract_dir)
    except OSError as e:
        # The download stays in staging for the retry
        return (f"MV_FAIL:{e}", rel, dl_bytes)

    # Cleanup downloaded zip
    downloaded.unlink(missing_ok=True)
    # Best-effort: prune empty parents under STAGING/dl
    try:
        downloaded.parent.rmdir()
    except OSError:
        pass
    return ("OK", rel, dl_bytes)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modalities", nargs="+", default=["radar", "lidar"],
                    choices=["radar", "lidar", "camera", "labels", "calibration"])
    ap.add_argument("--max-gb", type=float, default=0,
                    help="Stop after this many GB downloaded this run (0 = no limit).")
    ap.add_argument("--limit", type=int, default=0,
                    help="Stop after this many entries processed (0 = no limit).")
    ap.add_argument("--workers", type=int, default=3,
                    help="Parallel download+extract workers.")
    ap.add_argument("--sensors", nargs="*", default=[],
                    help="Restrict to these sensor names.")
    args = ap.parse_args()

    STAGING.mkdir(parents=True, exist_ok=True)
    (STAGING / "zips").mkdir(exist_ok=True)
    (STAGING / "ex").mkdir(exist_ok=True)
    (STAGING / "dl").mkdir(exist_ok=True)

    entries = json.loads(MANIFEST.read_text())
    todo = [e for e in entries
            if e["modality"] in args.modalities
            and (not args.sensors or e["sensor"] in args.sensors)]
    # Filter to missing
    todo_missing = []
    for e in todo:
        if not is_complete(e):
            todo_missing.append(e)
    # Smallest-first so quick validation wins
    todo_missing.sort(key=lambda e: e["size"])

    if args.max_gb:
        budget = int(args.max_gb * 1e9)
    else:
        budget = 0

    total_bytes = sum(e["size"] for e in todo_missing)
    print(f"[plan] {len(todo_missing):,} zips missing across "
          f"{sorted(set(e['modality'] for e in todo_missing))}"
          f"  ({total_bytes/1e9:.1f} GB raw)", flush=True)
    if budget:
        print(f"[plan] budget: {args.max_gb} GB", flush=True)
    if args.limit:
        todo_missing = todo_missing[:args.limit]
        print(f"[plan] limited to first {len(todo_missing)} entries", flush=True)

    done_ok = done_skip = done_fail = 0
    bytes_downloaded = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(process_one, e): e for e in todo_missing}
        for fut in as_completed(futs):
            e = futs[fut]
            try:
                status, rel, n = fut.result()
            except Exception as err:
                status, rel, n = (f"EXC:{err}", "?", 0)
            if status == "OK":
                done_ok += 1; bytes_downloaded += n
            elif status == "SKIP":
                done_skip += 1
            else:
                done_fail += 1
            elapsed = time.time() - t0
            rate = bytes_downloaded / elapsed if elapsed > 0 else 0
            done = done_ok + done_skip + done_fail
            print(f"[{done}/{len(todo_missing)}] {status:14s} "
                  f"{rel}  (dl={bytes_downloaded/1e9:.1f}GB, "
                  f"{rate/1e6:.1f} MB/s)", flush=True)
            if budget and bytes_downloaded >= budget:
                print(f"[BUDGET HIT] stopping, {bytes_downloaded/1e9:.1f} GB downloaded",
                      flush=True)
                for f in futs:
                    f.cancel()
                break

    print(f"\n[summary] ok={done_ok}  skipped={done_skip}  failed={done_fail}"
          f"  downloaded={bytes_downloaded/1e9:.2f} GB"
          f"  elapsed={(time.time()-t0)/60:.1f} min", flush=True)
    return 0 if done_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
