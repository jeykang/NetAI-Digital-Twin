"""Zip extraction: a chunk directory is complete or it is not there."""
import os
import shutil
import stat
import subprocess
import time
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


def _extract(root, tmp_path, script="extract_zips.sh", code=LAKEHOUSE / "nvidia_ingestion", programs=None,
             **options):
    """Run one of the two scripts. `programs`: directory of stand-ins for the tools it calls."""
    if not shutil.which("unzip"):
        pytest.skip("requires unzip")
    env = {**os.environ, "EXTRACT_PARALLEL": "2", "EXTRACT_LOG": str(tmp_path / "extract.log"),
           "EXTRACT_STAGING": str(tmp_path / "staging"), **options}
    if programs:
        env["PATH"] = f"{programs}{os.pathsep}{env['PATH']}"
    return subprocess.run(["bash", str(code / script), str(root)], env=env, cwd=tmp_path,
                          capture_output=True, text=True, timeout=120)


def _program(directory, name, text):
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(f"#!/bin/sh\n{text}\n")
    (directory / name).chmod(0o755)
    return directory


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
    expect(not list(sensor.glob(".*.extracting")), f"temporary directories left behind: {list(sensor.glob('.*'))}")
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
    expect(not list(sensor.glob(".*.extracting")), f"temporary directories left behind: {list(sensor.glob('.*'))}")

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


BOTH = pytest.mark.parametrize("script", ["extract_zips.sh", "extract_remaining.sh"])
LOCK = ".extraction.lock"
TRACKED = "a87729de-9b43-4e2c-834c-4695ae82c8e4"       # on withdrawn_clips.csv


def _withdraw(root, *clip_ids):
    """What an audit of the local copy leaves for clips that its index does not have."""
    (root / ".withdrawn").mkdir(parents=True, exist_ok=True)
    rows = "".join(f"{clip_id},not in the index\n" for clip_id in clip_ids)
    (root / ".withdrawn/not_in_index.csv").write_text("clip_id,reason\n" + rows)


# The audit takes the files of withdrawn clips out of a chunk directory. When its zip is
# still there, the scripts must not take it for half-extracted and bring the clips back
@BOTH
def test_files_of_withdrawn_clips_are_never_unpacked(tmp_path, script):
    root = tmp_path / "data set"
    sensor = root / "lidar" / SENSOR
    _withdraw(root, "clip-b", "clip c with spaces", "clip-d", "clip [e]")
    members = {**MEMBERS, "clip [e].lidar_top_360fov.parquet": b"e" * 50,
               f"{TRACKED}.lidar_top_360fov.parquet": b"t" * 60,
               "clip-bb.lidar_top_360fov.parquet": b"B" * 70}          # another clip than clip-b
    kept = {name: members[name] for name in ("clip-a.lidar_top_360fov.parquet", "clip-bb.lidar_top_360fov.parquet")}
    audited, fresh, partial, only_withdrawn = (sensor / f"{SENSOR}.chunk_{n}" for n in ("0001", "0002", "0003", "0004"))
    for chunk in (audited, fresh, partial):
        _archive(chunk.with_name(chunk.name + ".zip"), members)
    _archive(only_withdrawn.with_name(only_withdrawn.name + ".zip"), {f"{TRACKED}.lidar_top_360fov.parquet": b"t"})
    audited.mkdir()
    for name, data in kept.items():
        (audited / name).write_bytes(data)
    # one file of a withdrawn clip is still there: removing it is the audit's job
    partial.mkdir()
    (partial / "clip-b.lidar_top_360fov.parquet").write_bytes(b"as it was")

    run = _extract(root, tmp_path, script)
    expect(run.returncode == 0, f"extraction failed: {run.stdout}\n{run.stderr}")
    expect(_contents(audited) == kept, f"clips that the audit had removed are back: {sorted(_contents(audited))}")
    expect(_contents(fresh) == kept, f"unpacked: {sorted(_contents(fresh))}")
    expect(_contents(partial) == {**kept, "clip-b.lidar_top_360fov.parquet": b"as it was"},
           f"unpacked over a directory with a withdrawn clip: {sorted(_contents(partial))}")
    expect(not only_withdrawn.exists(), "a chunk of withdrawn clips only got a directory")
    expect("5 files of withdrawn clips left out" in run.stdout and "1 files of withdrawn clips left out" in run.stdout,
           f"the output does not say how many files were left out: {run.stdout}")
    # only the zip still has the clips that are on nobody's list but the audit's
    zips = {p.name for p in root.rglob("*.zip")}
    expect(zips == {f"{chunk.name}.zip" for chunk in (audited, fresh, partial)}, f"zips left: {zips}")


# The audit names every clip that the local index lacks. With an index older than the archives
# those are good clips, and the extraction deleted them with the zip
@BOTH
def test_a_zip_is_not_deleted_on_the_word_of_the_audit_alone(tmp_path, script):
    root = tmp_path / "data"
    sensor = root / "lidar" / SENSOR
    new, mixed, tracked = (sensor / f"{SENSOR}.chunk_{n}.zip" for n in ("0900", "0901", "0902"))
    def files(*clips):
        return {f"{clip}.{SENSOR}.parquet": clip.encode() * 9 for clip in clips}
    _archive(new, files("clip-new"))
    _archive(mixed, files("clip-a", "clip-newer", TRACKED))
    _archive(tracked, files("clip-b", TRACKED))
    before = {path: path.read_bytes() for path in (new, mixed)}
    _withdraw(root, "clip-new", "clip-newer", TRACKED)

    said = []
    for _ in range(2):          # a zip that was kept is there again the next time
        run = _extract(root, tmp_path, script)
        said.append(run.stdout)
        expect(run.returncode == 0, f"extraction failed: {run.stdout}\n{run.stderr}")
        zips = {path: path.read_bytes() for path in root.rglob("*.zip")}
        expect(zips == before, f"zips left: {sorted(path.name for path in zips)}")
        expect(_contents(mixed.with_suffix("")) == files("clip-a") and _contents(tracked.with_suffix("")) == files("clip-b"),
               f"unpacked: {sorted(str(p.relative_to(sensor)) for p in sensor.rglob('*.parquet'))}")
    expect(said[0].count("[KEPT] /") == 2, f"nothing says that zips were kept: {said[0]}")
    # with an index that was replaced since, the list is out of date: the audit comes first
    how = " ".join(said[0].split())
    expect(0 < how.find("run the audit again") < how.find("EXTRACT_TRUST_AUDIT=1"), f"how to go on: {how}")
    _withdraw(root, "clip-newer", TRACKED)
    run = _extract(root, tmp_path, script)
    expect(run.returncode == 0 and _contents(new.with_suffix("")) == files("clip-new") and not new.exists(),
           f"a clip that is no longer listed: {run.stdout}")
    expect(mixed.read_bytes() == before[mixed], "the zip with a clip that still is listed")

    run = _extract(root, tmp_path, EXTRACT_TRUST_AUDIT="1")
    expect(run.returncode == 0 and not list(root.rglob("*.zip")) and "[KEPT]" not in run.stdout,
           f"the list was confirmed: {run.stdout}")


# Without the ids the scripts would unpack the withdrawn clips, so they must not start
@BOTH
@pytest.mark.parametrize("missing", ["module", "python3", "column", "ids"])
def test_extraction_stops_when_the_withdrawn_clips_are_unknown(tmp_path, script, missing):
    root = tmp_path / "data"
    zipped = root / "lidar" / SENSOR / f"{SENSOR}.chunk_0001.zip"
    _archive(zipped)
    code = tmp_path / "code"
    code.mkdir()
    for name in (script, "withdrawn.py", "withdrawn_clips.csv"):
        shutil.copy(LAKEHOUSE / "nvidia_ingestion" / name, code)
    programs = None
    if missing == "module":
        (code / "withdrawn.py").unlink()
    elif missing == "python3":
        programs = _program(tmp_path / "bin", "python3", "exit 127")
    elif missing == "ids":      # a python3 that succeeds without printing anything
        programs = _program(tmp_path / "bin", "python3", "exit 0")
    else:
        (root / ".withdrawn").mkdir()
        (root / ".withdrawn/not_in_index.csv").write_text("clip\nclip-a\n")
    before = sorted(root.rglob("*"))

    run = _extract(root, tmp_path, script, code, programs)
    expect(run.returncode != 0 and "ERROR" in run.stdout, f"carried on without the list: {run.stdout}")
    after = sorted(p for p in root.rglob("*") if p.name != LOCK)
    expect(after == before and not (tmp_path / "staging").exists(), f"something was changed: {after}")


# Two runs at once: the second cleared the directory that the first had checked and was about
# to move into place, and the first then deleted the zip
@BOTH
def test_a_second_extraction_does_not_start_while_one_is_running(tmp_path, script):
    fcntl = pytest.importorskip("fcntl")
    if not shutil.which("flock"):
        pytest.skip("requires flock")
    root = tmp_path / "data"
    chunk = root / "lidar" / SENSOR / f"{SENSOR}.chunk_0001"
    zipped = chunk.with_name(chunk.name + ".zip")
    _archive(zipped)
    with open(chunk.parent / LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run = _extract(root, tmp_path, script)
        expect(run.returncode != 0 and "Another extraction is running" in run.stdout, f"it started: {run.stdout}")
        expect(zipped.exists() and not chunk.exists(), "it extracted something")
    run = _extract(root, tmp_path, script)
    expect(run.returncode == 0 and _contents(chunk) == MEMBERS, f"after the first run has ended: {run.stdout}")


# A run on the dataset and one on a sensor in it work on the same archives. So do two that reach
# them under different names, also where there is no index and a part lies on another disk
@BOTH
@pytest.mark.parametrize("running", [".", "lidar"], ids=["dataset", "sensors on another disk"])
def test_extractions_that_meet_in_a_directory_exclude_each_other(tmp_path, script, running):
    if not shutil.which("flock"):
        pytest.skip("requires flock")
    root = tmp_path / "data"
    chunk = root / "lidar" / SENSOR / f"{SENSOR}.chunk_0001"
    zipped = chunk.with_name(chunk.name + ".zip")
    if running == "lidar":
        (tmp_path / "disk 2/lidar").mkdir(parents=True)
        root.mkdir()
        (root / "lidar").symlink_to(tmp_path / "disk 2/lidar")
    _archive(zipped)
    _archive(root / "radar/radar_x/radar_x.chunk_0001.zip")
    (tmp_path / "other name").symlink_to(root / "lidar")
    # the first run gets as far as its first unzip and stays there until the file "go on" exists
    programs = _program(tmp_path / "bin", "unzip", f"""
touch '{tmp_path}/started'
while [ ! -e '{tmp_path}/go on' ]; do sleep 0.05; done
exec {shutil.which("unzip")} "$@" """)
    first = subprocess.Popen(
        ["bash", str(LAKEHOUSE / "nvidia_ingestion" / script), str(root / running)], stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}", "EXTRACT_LOG": str(tmp_path / "log"),
             "EXTRACT_STAGING": str(tmp_path / "staging of the first")})
    try:
        for _ in range(600):
            if (tmp_path / "started").exists():
                break
            time.sleep(0.05)
        places = [root / "lidar", root / "lidar" / SENSOR, tmp_path / "other name"]
        for place in places + ([root] if running == "." else []):       # find does not follow the link
            for second in ("extract_zips.sh", "extract_remaining.sh"):
                run = _extract(place, tmp_path, second)
                expect(run.returncode != 0 and "Another extraction is running" in run.stdout,
                       f"{second} started on {place}: {run.stdout}")
        if running == "lidar":
            run = _extract(root / "radar", tmp_path, script)
            expect(run.returncode == 0 and "[DONE]" in run.stdout, f"nobody works on the radar: {run.stdout}")
    finally:
        (tmp_path / "go on").touch()
        said, _ = first.communicate(timeout=60)
    expect(first.returncode == 0 and _contents(chunk) == MEMBERS and not zipped.exists(), f"the first run: {said}")


# A server without locks, or a lock file of somebody else, must not keep a single run from working
@BOTH
@pytest.mark.parametrize("reason", ["no flock", "no file"])
def test_extraction_works_where_nothing_can_be_locked(tmp_path, script, reason):
    root = tmp_path / "data"
    chunk = root / "lidar" / SENSOR / f"{SENSOR}.chunk_0001"
    _archive(chunk.with_name(chunk.name + ".zip"))
    programs = None
    if reason == "no flock":
        programs = _program(tmp_path / "bin", "flock", "echo 'No locks available' >&2; exit 71")
    else:
        (chunk.parent / LOCK).mkdir()
    run = _extract(root, tmp_path, script, programs=programs)
    expect("WARNING: Cannot lock" in run.stdout, f"the missing lock is not mentioned: {run.stdout}")
    expect(run.returncode == 0 and _contents(chunk) == MEMBERS, f"not extracted: {run.stdout}")


# There, a second run can still clear the checked directory just before it is moved, or put its
# own in that place
@BOTH
@pytest.mark.parametrize("other", ["clears", "was faster"])
def test_a_zip_is_deleted_only_when_its_files_have_arrived(tmp_path, script, other):
    root = tmp_path / "data"
    chunk = root / "lidar" / SENSOR / f"{SENSOR}.chunk_0001"
    zipped = chunk.with_name(chunk.name + ".zip")
    _archive(zipped)
    meanwhile = {"clears": 'rm -rf "$from"/*', "was faster": 'mkdir -p "$to" && echo half > "$to/clip-a.x.parquet"'}
    programs = _program(tmp_path / "bin", "mv", f"""
for argument; do from="$to"; to="$argument"; done
{meanwhile[other]}
exec {shutil.which("mv")} "$@" """)
    run = _extract(root, tmp_path, script, programs=programs)
    expect(run.returncode != 0 and zipped.exists(), f"the zip is gone, and its files are not there: {run.stdout}")
    expect(not [p for p in chunk.rglob("*") if p.is_dir() and p.name != "nested"],
           f"one directory was moved into the other: {sorted(chunk.rglob('*'))}")


# The conflict score, the behavioural score and the evaluation open the zip of a label chunk.
# Without the zip, the clips look as if there were no other road users
@BOTH
def test_label_archives_stay_zipped(tmp_path, script):
    root = tmp_path / "data"
    labels = root / "labels/obstacle.offline/obstacle.offline.chunk_0001.zip"
    egomotion = root / "labels/egomotion/egomotion.chunk_0001.zip"
    _archive(labels, {"clip-a.obstacle.offline.parquet": b"boxes"})
    _archive(egomotion, {"clip-a.egomotion.parquet": b"poses"})
    before = labels.read_bytes()

    for _ in range(2):          # the second time nothing else is left to do
        run = _extract(root, tmp_path, script)
        expect(run.returncode == 0, f"extraction failed: {run.stdout}\n{run.stderr}")
        expect(labels.is_file() and labels.read_bytes() == before and not labels.with_suffix("").exists(),
               "a label archive was unpacked or deleted")
        expect("1 label archives" in run.stdout, f"the output does not mention the label archives: {run.stdout}")
        expect("Remaining zips: 1" not in run.stdout, f"the label archive is counted as left over: {run.stdout}")
    expect(_contents(egomotion.with_suffix("")) == {"clip-a.egomotion.parquet": b"poses"} and not egomotion.exists(),
           "the other label archives were not extracted")


def test_staged_extraction_does_not_call_an_unread_source_extracted(tmp_path):
    run = _extract(tmp_path / "not mounted", tmp_path, "extract_remaining.sh")
    expect(run.returncode != 0 and "already extracted" not in run.stdout,
           f"a source directory that does not exist was reported as extracted: {run.stdout}")

    # find reports a directory that it cannot read, and goes on
    root = tmp_path / "data"
    _archive(root / "lidar" / SENSOR / f"{SENSOR}.chunk_0001.zip")
    programs = _program(tmp_path / "bin", "find", f'{shutil.which("find")} "$@"; exit 1')
    for expected in ("[DONE]", "could not be searched"):        # first with, then without a zip to extract
        run = _extract(root, tmp_path, "extract_remaining.sh", programs=programs)
        expect(run.returncode != 0 and expected in run.stdout and "already extracted" not in run.stdout,
               f"a source directory that was only partly read was reported as extracted: {run.stdout}")
