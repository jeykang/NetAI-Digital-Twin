"""Zip extraction: a chunk directory is complete or it is not there."""
import os
import shutil
import stat
import subprocess
import zipfile

import pytest

from .contracts import LAKEHOUSE, expect

SENSOR = "lidar_top_360fov"
MEMBERS = {
    "clip-a.lidar_top_360fov.parquet": b"a" * 5000,
    "clip-b.lidar_top_360fov.parquet": b"b" * 7000,
    "clip c with spaces.lidar_top_360fov.parquet": b"c" * 3000,
    "nested/clip-d.lidar_top_360fov.parquet": b"d" * 100,
}


def _archive(path, members=MEMBERS):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        # A directory entry written from a bare ZipInfo carries no search bit for its
        # owner. unzip applies that to the directory once the files are out, and
        # anyone but root can then neither count nor remove what is inside.
        archive.writestr(zipfile.ZipInfo("nested/"), b"")
        for name, data in members.items():
            archive.writestr(name, data)


def _closed_directories(directory):
    """Directories at or below `directory` that their owner cannot read, write or search."""
    found = [str(directory)] if directory.is_dir() else []
    for current, names, _ in os.walk(directory):
        found.extend(os.path.join(current, name) for name in names)
    return [d for d in found if stat.S_IMODE(os.stat(d).st_mode) & 0o700 != 0o700]


def _extract(root, tmp_path):
    if not shutil.which("unzip"):
        pytest.skip("requires unzip")
    return subprocess.run(
        ["bash", str(LAKEHOUSE / "nvidia_ingestion/extract_zips.sh"), str(root)],
        env={**os.environ, "EXTRACT_PARALLEL": "2", "EXTRACT_LOG": str(tmp_path / "extract.log")},
        capture_output=True, text=True, timeout=120,
    )


def _contents(directory):
    return {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


# Review finding: a half-extracted chunk was skipped as "already extracted", and the
# zip was deleted without checking what had been written
def test_interrupted_extraction_is_completed_not_skipped(tmp_path):
    root = tmp_path / "data"
    sensor = root / "lidar" / SENSOR
    chunks = {name: sensor / f"{SENSOR}.chunk_{name}" for name in ("0001", "0002", "0003", "0004")}
    for chunk in chunks.values():
        _archive(chunk.with_name(chunk.name + ".zip"))

    # 0002: an earlier run died part-way, one file missing and one cut short
    chunks["0002"].mkdir()
    (chunks["0002"] / "clip-a.lidar_top_360fov.parquet").write_bytes(MEMBERS["clip-a.lidar_top_360fov.parquet"])
    (chunks["0002"] / "clip-b.lidar_top_360fov.parquet").write_bytes(b"b" * 10)
    # 0003: extraction had finished, only the zip was not removed yet
    for name, data in MEMBERS.items():
        target = chunks["0003"] / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    # 0004: leftovers of an extraction that was killed before its directory was moved in
    leftover = sensor / f".{SENSOR}.chunk_0004.extracting"
    leftover.mkdir()
    (leftover / "clip-a.lidar_top_360fov.parquet").write_bytes(b"a")

    run = _extract(root, tmp_path)
    expect(run.returncode == 0, f"extraction failed: {run.stdout}\n{run.stderr}")
    for name, chunk in chunks.items():
        expect(_contents(chunk) == MEMBERS, f"chunk {name} is incomplete after the run: {sorted(_contents(chunk))}")
        expect(not _closed_directories(chunk),
               f"chunk {name} has directories its owner cannot use: {_closed_directories(chunk)}")
    expect(not list(root.rglob("*.zip")), "zips of verified chunks were kept")
    expect(not list(sensor.glob(".*")), f"temporary directories left behind: {list(sensor.glob('.*'))}")
    expect("[RESUME]" in run.stdout and "already complete" in run.stdout, run.stdout)


def test_unverified_extraction_keeps_the_zip(tmp_path):
    root = tmp_path / "data"
    sensor = root / "lidar" / SENSOR
    good, broken, foreign = (sensor / f"{SENSOR}.chunk_{n}" for n in ("0001", "0002", "0003"))
    for chunk in (good, broken, foreign):
        _archive(chunk.with_name(chunk.name + ".zip"))
    # 0002: the archive itself is damaged (cut off in the middle of its data)
    damaged = broken.with_name(broken.name + ".zip")
    damaged.write_bytes(damaged.read_bytes()[:6000])
    # 0003: the directory holds a file that is not from the archive
    foreign.mkdir()
    (foreign / "notes.txt").write_text("not part of the dataset")

    run = _extract(root, tmp_path)
    expect(run.returncode != 0, "a failed extraction was reported as success")
    expect(_contents(good) == MEMBERS and not good.with_name(good.name + ".zip").exists(),
           "one bad archive stopped the others from being extracted")
    expect(damaged.exists() and not broken.exists(),
           "a damaged archive was deleted, or left a directory that looks like a chunk")
    expect(foreign.with_name(foreign.name + ".zip").exists() and (foreign / "notes.txt").exists(),
           "a directory that does not match its archive lost its zip or its files")
    expect(not list(sensor.glob(".*")), f"temporary directories left behind: {list(sensor.glob('.*'))}")

    # the damaged archive is replaced by a good copy: the next run finishes the job
    _archive(damaged)
    (foreign / "notes.txt").unlink()
    again = _extract(root, tmp_path)
    expect(again.returncode == 0 and _contents(broken) == MEMBERS and _contents(foreign) == MEMBERS,
           f"the second run did not complete: {again.stdout}")
    expect(not _closed_directories(sensor), f"directories their owner cannot use: {_closed_directories(sensor)}")
    expect(not list(root.rglob("*.zip")), "zips of verified chunks were kept")


# The staging variant had the same skip rule: any file in the directory meant "done"
def test_staged_extraction_also_completes_partial_chunks(tmp_path):
    if not shutil.which("unzip"):
        pytest.skip("requires unzip")
    root = tmp_path / "data"
    sensor = root / "lidar" / SENSOR
    fresh, partial, foreign = (sensor / f"{SENSOR}.chunk_{n}" for n in ("0001", "0002", "0003"))
    for chunk in (fresh, partial, foreign):
        _archive(chunk.with_name(chunk.name + ".zip"))
    partial.mkdir()
    (partial / "clip-a.lidar_top_360fov.parquet").write_bytes(b"a" * 10)      # cut short
    foreign.mkdir()
    (foreign / "notes.txt").write_text("not part of the dataset")

    run = subprocess.run(
        ["bash", str(LAKEHOUSE / "nvidia_ingestion/extract_remaining.sh"), str(root)],
        env={**os.environ, "EXTRACT_PARALLEL": "2", "EXTRACT_STAGING": str(tmp_path / "staging")},
        capture_output=True, text=True, timeout=120,
    )
    expect(_contents(fresh) == MEMBERS and _contents(partial) == MEMBERS,
           f"chunks are incomplete after the run: {run.stdout}")
    expect(not _closed_directories(sensor) and not _closed_directories(tmp_path / "staging"),
           f"directories their owner cannot use: {_closed_directories(sensor)}")
    expect(not fresh.with_name(fresh.name + ".zip").exists()
           and not partial.with_name(partial.name + ".zip").exists(), "zips of verified chunks were kept")
    expect(run.returncode != 0 and "[FAIL-FOREIGN]" in run.stdout
           and _contents(foreign) == {"notes.txt": b"not part of the dataset"}
           and foreign.with_name(foreign.name + ".zip").exists(),
           f"a directory with files of its own was replaced: {run.stdout}")
