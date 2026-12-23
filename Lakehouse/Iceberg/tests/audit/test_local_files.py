"""Programs that move, check and upload the files of the local copy of the dataset."""
import errno
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from .contracts import LAKEHOUSE, expect

RADAR = "radar_front_center_srr_0"
CALIBRATION = "camera_intrinsics"


@pytest.fixture
def redownload(tmp_path, monkeypatch):
    """The re-download program on a small dataset, with a stand-in for `hf download`."""
    from nvidia_ingestion import redownload_missing as tool

    dataset, hub = tmp_path / "nvidia-physicalai-av-subset", tmp_path / "hub"
    chunk = hub / "radar" / RADAR / f"{RADAR}.chunk_0001.zip"
    chunk.parent.mkdir(parents=True)
    with zipfile.ZipFile(chunk, "w") as archive:
        for clip in "abcd":
            archive.writestr(f"clip-{clip}.{RADAR}.parquet", clip.encode() * 5000)
    bare = hub / "calibration" / CALIBRATION / f"{CALIBRATION}.chunk_0001.parquet"
    bare.parent.mkdir(parents=True)
    bare.write_bytes(b"c" * 5000)
    dataset.mkdir()
    (dataset / "transfer_manifest.json").write_text(json.dumps([
        {"dst": f"/mnt/netai-e2e/{dataset.name}/{path.relative_to(hub)}", "size": path.stat().st_size,
         "modality": path.relative_to(hub).parts[0], "sensor": path.parent.name} for path in (chunk, bare)]))
    programs = tmp_path / "bin"
    programs.mkdir()
    (programs / "hf").write_text(             # hf download REPO FILE --repo-type dataset --local-dir DIR
        f'#!/bin/sh\nmkdir -p "$7/$(dirname "$3")" && cp "{hub}/$3" "$7/$3"\n')
    (programs / "hf").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(tool, "SUBSET_ROOT", dataset)
    monkeypatch.setattr(tool, "MANIFEST", dataset / "transfer_manifest.json")
    monkeypatch.setattr(tool, "STAGING", tmp_path / "staging")
    monkeypatch.setattr("sys.argv", ["redownload_missing.py", "--modalities", "radar", "calibration", "--workers", "1"])
    return tool, dataset / "radar" / RADAR / f"{RADAR}.chunk_0001", dataset / "calibration" / CALIBRATION / bare.name


def _full_disk(source, target):
    """shutil.move to another disk that fills up: a part of the files arrives, one of them cut short."""
    source, target = Path(source), Path(target)
    if source.is_dir():
        target.mkdir()
        for count, file in enumerate(sorted(source.iterdir())):
            if count < 2:
                (target / file.name).write_bytes(file.read_bytes()[:5000 - count * 100])
    else:
        target.write_bytes(source.read_bytes()[:3000])
    raise OSError(errno.ENOSPC, "No space left on device")


# A chunk of which only a part arrived must not look finished to the next run
def test_partly_moved_chunk_is_downloaded_again(redownload, monkeypatch):
    tool, chunk, bare = redownload
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "move", _full_disk)
        expect(tool.main() == 1, "a failed move was reported as success")
    expect(not chunk.exists() and not bare.exists(), "a part of a chunk got the name of the chunk")
    expect(not list(chunk.parent.iterdir()), f"left on the full disk: {list(chunk.parent.iterdir())}")

    expect(tool.main() == 0, "the second run failed")
    expect(sorted(p.name[:6] for p in chunk.iterdir()) == ["clip-a", "clip-b", "clip-c", "clip-d"]
           and all(p.stat().st_size == 5000 for p in chunk.iterdir()), f"incomplete: {list(chunk.iterdir())}")
    expect(bare.stat().st_size == 5000, f"{bare.name}: {bare.stat().st_size} bytes")
    expect(not list(tool.STAGING.rglob("*.zip")), "the download was not removed")


# A part of a chunk under the chunk's own name is recognised by its download, which is
# removed from staging only after everything has arrived
def test_chunk_that_does_not_match_its_download_is_not_complete(redownload, capsys):
    tool, chunk, bare = redownload
    rel = {path: path.relative_to(tool.SUBSET_ROOT) for path in (chunk.with_suffix(".chunk_0001.zip"), bare)}
    for path, name in rel.items():
        staged = tool.STAGING / "dl" / path.parent.name / name
        staged.parent.mkdir(parents=True)
        shutil.copy(tool.SUBSET_ROOT.parent / "hub" / name, staged)
        path.parent.mkdir(parents=True)
    chunk.mkdir()
    (chunk / f"clip-a.{RADAR}.parquet").write_bytes(b"a" * 5000)
    bare.write_bytes(b"c" * 3000)
    (chunk / "notes.txt").write_text("not from the archive")

    expect(tool.main() == 1 and "NOT_IN_ARCHIVE:notes.txt" in capsys.readouterr().out
           and (chunk / "notes.txt").exists(), "a file that is not in the archive was overwritten in silence")
    expect(bare.stat().st_size == 5000, f"{bare.name}: {bare.stat().st_size} bytes")
    (chunk / "notes.txt").unlink()
    expect(tool.main() == 0 and len(list(chunk.iterdir())) == 4, f"incomplete: {list(chunk.iterdir())}")

    # finished chunks are left alone, also when an audit has removed files from them since
    (chunk / f"clip-d.{RADAR}.parquet").unlink()
    capsys.readouterr()
    expect(tool.main() == 0 and len(list(chunk.iterdir())) == 3, f"downloaded again: {list(chunk.iterdir())}")
    expect("[plan] 0 zips missing" in capsys.readouterr().out, "finished entries are still planned")


def _scan(monkeypatch, *arguments):
    from nvidia_ingestion import scan_camera_corrupt as tool

    monkeypatch.setattr("sys.argv", ["scan_camera_corrupt.py", *map(str, arguments)])
    return tool.main() or 0


# The lists are tracked in git. A scan that finds nothing, or cannot read everything, must
# not replace them, and the number after --workers is not the directory to scan
def test_camera_scan_does_not_empty_its_lists(tmp_path, monkeypatch, capsys):
    from nvidia_ingestion import scan_camera_corrupt as tool

    monkeypatch.setattr(tool, "OUTDIR", str(tmp_path / "lists"))
    monkeypatch.chdir(tmp_path)
    camera = tmp_path / "camera"
    front, rear = camera / "camera_front", camera / "camera_rear"
    for directory in (front, rear):
        directory.mkdir(parents=True)
        (directory / f"clip-good.{directory.name}.mp4").write_bytes(b"\0\0\0\x18ftypmp42")
        (directory / f"clip-bad.{directory.name}.mp4").write_bytes(b"")

    def lists():
        return {p.name: p.read_text().splitlines() for p in (tmp_path / "lists").iterdir()}

    per_file, per_clip = "camera_corrupt_full_per_file.csv", "camera_corrupt_full_per_clip.csv"
    for arguments in (["--workers", 3, camera], [camera, "--workers", 3], ["--workers=3", camera]):
        expect(_scan(monkeypatch, *arguments) == 0, f"{arguments}: the scan failed")
        expect(f"root={camera} workers=3" in capsys.readouterr().out, f"{arguments} were misread")
        expect(lists() == {per_file: ["clip_id,sensor,reason", "clip-bad,camera_front,Too small: 0 bytes",
                                      "clip-bad,camera_rear,Too small: 0 bytes"],
                           per_clip: ["clip_id,reasons,bad_file_count", "clip-bad,Too small,2"]}, f"{lists()}")
    complete = lists()

    empty = tmp_path / "not mounted"
    empty.mkdir()
    for root in (empty, tmp_path / "missing"):
        expect(_scan(monkeypatch, root) != 0 and lists() == complete, f"{root.name}: {lists()}")

    # a directory or a file that the scan may not read (simulated: root may read everything)
    scandir, getsize = os.scandir, os.path.getsize

    def denied(function, path):
        def call(argument):
            if os.fspath(argument) == str(path):
                raise PermissionError(errno.EACCES, "Permission denied", str(argument))
            return function(argument)
        return call

    video = rear / "clip-good.camera_rear.mp4"
    for module, name, function, path in ((os, "scandir", scandir, rear), (os.path, "getsize", getsize, video)):
        with monkeypatch.context() as patch:
            patch.setattr(module, name, denied(function, path))
            capsys.readouterr()
            code = _scan(monkeypatch, camera)
        found = lists()
        expect({name: found[name] for name in complete} == complete, f"{path.name} unreadable: {found}")
        expect(code != 0 and str(path) in capsys.readouterr().err, f"exit code {code}, {path} is not named")
        expect("clip-bad,camera_front,Too small: 0 bytes" in found["camera_corrupt_full_per_file.incomplete.csv"],
               f"the result of the incomplete scan is lost: {found}")


@pytest.fixture
def upload(tmp_path):
    """Run the uploader as a command, with a stand-in for the S3 client that only notes the keys."""
    stubs = tmp_path / "stubs"
    (stubs / "botocore").mkdir(parents=True)
    (stubs / "botocore/__init__.py").write_text("")
    (stubs / "botocore/config.py").write_text("def Config(**options):\n    return None\n")
    (stubs / "boto3.py").write_text(
        "class client:\n    def __init__(self, *args, **options):\n        pass\n"
        "    def put_object(self, Key, **options):\n        print('PUT', Key)\n")

    def run(*arguments):
        done = subprocess.run(
            [sys.executable, "-m", "nvidia_ingestion.stream_to_s3", *map(str, arguments)], cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": f"{stubs}{os.pathsep}{LAKEHOUSE}"}, capture_output=True, text=True)
        keys = sorted(line.split(" ", 1)[1] for line in done.stdout.splitlines() if line.startswith("PUT "))
        return done.returncode, keys, done.stdout + done.stderr

    return run


# The upload reads zips only, and after an extraction there are none. It has to say what it
# did not send, and must not end with exit code 0
def test_upload_reports_what_is_not_in_a_zip(tmp_path, upload):
    source = tmp_path / "data"
    sensors = {"egomotion": "labels/egomotion/egomotion", "lidar": "lidar/lidar_top_360fov/lidar_top_360fov"}
    for table, start in sensors.items():
        for chunk in ("0001", "0002"):
            path = source / f"{start}.chunk_{chunk}.zip"
            path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(f"clip-{chunk}.{path.parent.name}.parquet", table)
    code, everything, output = upload("--source", source, "--all")
    expect(code == 0 and len(everything) == 4, f"exit code {code}: {output}")

    def unpack(chunk):
        path = source / f"{sensors['lidar']}.chunk_{chunk}.zip"
        with zipfile.ZipFile(path) as archive:
            archive.extractall(path.with_suffix(""))
        path.unlink()

    # one chunk unpacked: the upload sends the other one, and does not look complete
    unpack("0001")
    code, keys, output = upload("--source", source, "--all")
    expect(len(keys) == 3 and code == 1 and "1 chunks without a zip" in output, f"exit code {code}: {output}")
    code, keys, output = upload("--source", source, "--sensor", "lidar", "--max-chunks", "1")
    expect(len(keys) == 1 and code == 0, f"a limited upload is what was asked for, exit code {code}: {output}")

    unpack("0002")
    for options in ([], ["--dry-run"], ["--max-chunks", "1"]):
        code, keys, output = upload("--source", source, "--all", *options)
        expect(code == 1 and "lidar: 0 files" in output and "2 chunks without a zip" in output,
               f"{options}: exit code {code}: {output}")

    # the command from the message sends them, under the same keys
    path = output.split("--path '")[1].split("'")[0]
    code, keys, output = upload("--path", path, "--table", "lidar")
    expect(code == 0 and keys == [k for k in everything if "/lidar/" in k], f"exit code {code}: {output}")

    code, keys, output = upload("--source", source, "--sensor", "radar")
    expect(code == 1 and not keys and "nothing to upload" in output, f"exit code {code}: {output}")


# full_ingest.py is documented as "python nvidia_ingestion/full_ingest.py". It then imports
# fuse_mount without the package, so that module has to work with and without it
def test_programs_that_import_fuse_mount_start_by_path_and_as_module(tmp_path):
    (tmp_path / "stubs/pyspark").mkdir(parents=True)
    (tmp_path / "stubs/pyspark/__init__.py").write_text("")
    (tmp_path / "stubs/pyspark/sql.py").write_text("class SparkSession:\n    pass\n")
    package = LAKEHOUSE / "nvidia_ingestion"
    environment = {**os.environ, "PYTHONPATH": str(tmp_path / "stubs")}
    for command, folders in (([str(package / "full_ingest.py"), "--help"], (tmp_path, LAKEHOUSE, package)),
                             ([str(package / "fuse_mount.py"), "status"], (tmp_path, LAKEHOUSE, package)),
                             (["-m", "nvidia_ingestion.full_ingest", "--help"], (LAKEHOUSE,)),
                             (["-m", "nvidia_ingestion.fuse_mount", "status"], (LAKEHOUSE,))):
        for folder in folders:
            run = subprocess.run([sys.executable, *command], cwd=folder, env=environment,
                                 capture_output=True, text=True)
            expect(run.returncode == 0, f"{command} from {folder}: {run.stderr[-300:]}")


# "[OK]" is for mounts that are gone, also where only one of the unmount programs is installed
def test_unmounting_reports_what_is_still_mounted(tmp_path, monkeypatch, capsys):
    from nvidia_ingestion import fuse_mount as tool

    root = tmp_path / "fuse root"
    dead, alive, neighbour = root / "lidar", root / "radar", tmp_path / "fuse root-2" / "lidar"
    table, busy, programs = tmp_path / "mounts", tmp_path / "busy", tmp_path / "bin"
    for directory in (dead, alive, neighbour, programs):
        directory.mkdir(parents=True)

    def mounted():
        return [line.split()[1].replace("\\040", " ") for line in table.read_text().splitlines()]

    # Stand-ins for /proc/mounts, which writes a blank as \040, and for the only installed
    # program, umount. The first line is the volume that the mount points are on.
    table.write_text("".join(
        f"{device} {point} {kind} rw 0 0\n".replace("fuse root", "fuse\\040root") for device, point, kind in (
            ("/dev/sdb1", root, "ext4"), ("ratarmount", dead, "fuse"), ("ratarmount", alive, "fuse.ratarmount"),
            ("ratarmount", neighbour, "fuse"))))
    (programs / "umount").write_text(f"""#!{sys.executable}
import os, sys
if os.path.exists({str(busy)!r}):
    sys.exit("umount: target is busy")
lines = open({str(table)!r}).readlines()
open({str(table)!r}, "w").writelines(l for l in lines if l.split()[1].replace("\\\\040", " ") != sys.argv[1])
""")
    (programs / "umount").chmod(0o755)
    monkeypatch.setenv("PATH", str(programs))
    monkeypatch.setattr(tool, "open", lambda path, *args, **options: open(
        table if path == "/proc/mounts" else path, *args, **options), raising=False)
    # ismount() is False for a mount whose process has died
    monkeypatch.setattr(os.path, "ismount", lambda path: str(path) == str(alive) and str(alive) in mounted())

    busy.touch()
    for point in (dead, alive):
        expect(tool.unmount_point(str(point)) is False, f"{point.name} is still mounted, but was reported as unmounted")
        expect("target is busy" in capsys.readouterr().out, "the reason is not reported")

    def unmount_all():
        monkeypatch.setattr("sys.argv", ["fuse_mount.py", "unmount", "--all", "--fuse-root", str(root)])
        try:
            tool.main()
        except SystemExit as stop:
            return stop.code
        return 0

    expect(unmount_all() == 1, "mounts that stayed were not reported in the exit code")
    expect("[OK]" not in capsys.readouterr().out and dead.is_dir(), "a mount that stayed was reported as unmounted")
    busy.unlink()
    expect(unmount_all() == 0 and capsys.readouterr().out.count("[OK]") == 2, "the mounts were not removed")
    # neither the volume nor the mounts under another root
    expect(mounted() == [str(root), str(neighbour)], f"mounted afterwards: {mounted()}")
    expect(not dead.exists() and not alive.exists(), "the mount points were not removed")


# Everything in the repository reads ./netai-e2e: without that mount the script has failed
def test_mount_script_reports_a_failed_bind_mount(tmp_path):
    share, repo, programs = tmp_path / "share", tmp_path / "netai-e2e", tmp_path / "bin"
    for directory in (share, programs):
        directory.mkdir()
    source = (LAKEHOUSE / "mount_netai_e2e.sh").read_text()
    expect('SYS_TARGET="/mnt/netai-e2e"' in source, "the test does not find the mount point in the script")
    script = tmp_path / "mount_netai_e2e.sh"
    script.write_text(source.replace('SYS_TARGET="/mnt/netai-e2e"', f'SYS_TARGET="{share}"'))
    # the share is mounted; ./netai-e2e is a mount once the file `bound` exists
    for name, text in (("sudo", 'exec "$@"'), ("mount", "exit 32"),
                       ("mountpoint", f'[ "$2" = "{share}" ] || [ -e "{tmp_path}/bound" ]')):
        (programs / name).write_text(f"#!/bin/sh\n{text}\n")
        (programs / name).chmod(0o755)

    def run():
        return subprocess.run(["bash", str(script)], capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}"})

    failed = run()
    expect(failed.returncode != 0 and "[FAIL] bind mount failed" in failed.stderr,
           f"exit code {failed.returncode} after a failed bind mount: {failed.stderr}")
    (tmp_path / "bound").touch()
    other = run()
    expect(other.returncode == 0 and f"{repo} does not show {share}" in other.stderr,
           f"another mount at the place of the share was not reported: {other.stderr}")
    repo.rmdir()
    repo.symlink_to(share)              # the same directory, like a bind mount
    same = run()
    expect(same.returncode == 0 and "does not show" not in same.stderr, f"a good mount was reported: {same.stderr}")
