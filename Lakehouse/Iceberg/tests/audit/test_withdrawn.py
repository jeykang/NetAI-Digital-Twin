"""Clips removed upstream, or left on disk without an index entry, must not be read."""
import csv
import io
import json
import os
import re
import subprocess
import sys
import zipfile

import pytest

from .contracts import LAKEHOUSE, expect

WITHDRAWN = "a87729de-9b43-4e2c-834c-4695ae82c8e4"
KEPT = "11111111-1111-1111-1111-111111111111"
INVALID = "22222222-2222-2222-2222-222222222222"
ORPHAN = "33333333-3333-3333-3333-333333333333"
UNTAGGED = "000065fa-dd58-4ee5-9976-517bf8b91e09"     # tracked list, no release names it
CAMERA = "camera_front_wide_120fov"


def test_tracked_list_names_the_clips_withdrawn_upstream():
    from nvidia_ingestion.withdrawn import TRACKED_LIST, tracked_withdrawn

    listed = tracked_withdrawn()
    expect(
        {c: row["release"] for c, row in listed.items() if row["release"]}
        == {WITHDRAWN: "26.12", "b7546427-a80c-4982-889a-a1c73d7a10cc": "26.11"},
        "the announced withdrawals changed",
    )
    # the rest: clips of the first download that no tagged release contains
    untagged = [c for c, row in listed.items() if not row["release"]]
    expect(len(untagged) == 781 and UNTAGGED in untagged, f"{len(untagged)} clips without a release")
    expect(all(row["reason"] for row in listed.values()), "a row has no reason recorded")
    expect(all(re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", c) for c in listed),
           "a clip id is not a lowercase UUID, so it would never match a file name")
    with open(TRACKED_LIST, newline="") as handle:
        expect(sum(1 for _ in csv.DictReader(handle)) == len(listed), "a clip is listed twice")

    # no tracked selection of clips may still name one of them
    for path in sorted((LAKEHOUSE / "bevfusion" / "cohort").glob("*.csv")):
        with open(path, newline="") as handle:
            named = {row["clip_id"] for row in csv.DictReader(handle)} & set(listed)
        expect(not named, f"{path.name} still lists withdrawn clip(s) {sorted(named)}")
    for path in sorted((LAKEHOUSE / "evaluation" / "cluster").glob("slice_manifest*.json")):
        manifest = json.loads(path.read_text())
        named = set(manifest.get("clips", [])) & set(listed)
        named |= {c for clips in manifest.get("clips_by_chunk", {}).values() for c in clips} & set(listed)
        expect(not named, f"{path.name} still lists withdrawn clip(s) {sorted(named)}")


def test_local_list_is_applied_and_order_is_kept(tmp_path, capsys):
    from nvidia_ingestion.withdrawn import drop_withdrawn, withdrawn_clip_ids

    expect(withdrawn_clip_ids(str(tmp_path)) == withdrawn_clip_ids(), "empty root changed the list")
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn" / "not_in_index.csv").write_text(f"clip_id,reason\n{ORPHAN},x\n")
    kept = drop_withdrawn([KEPT, ORPHAN, INVALID, WITHDRAWN], str(tmp_path), label="test")
    expect(kept == [KEPT, INVALID], f"kept {kept}")
    expect("skipping 2 clip(s)" in capsys.readouterr().out, "the drop was silent")
    (tmp_path / ".withdrawn" / "broken.csv").write_text("id\nabc\n")
    with pytest.raises(ValueError, match="no clip_id column"):
        withdrawn_clip_ids(str(tmp_path))


# A list that is there but cannot be read must not pass for "no clip is withdrawn"
def test_unreadable_local_list_is_an_error(tmp_path):
    from nvidia_ingestion import withdrawn

    (tmp_path / ".withdrawn").write_text("a file where the directory should be")
    with pytest.raises(OSError):
        withdrawn.withdrawn_clip_ids(str(tmp_path))


# The extraction scripts get the ids from this command line, from whatever directory they run in
def test_command_line_prints_every_withdrawn_id(tmp_path):
    from nvidia_ingestion.withdrawn import tracked_withdrawn

    root = tmp_path / "data"
    (root / "lidar/lidar_top_360fov").mkdir(parents=True)
    (root / ".withdrawn").mkdir()
    (root / ".withdrawn/not_in_index.csv").write_text(f"clip_id,reason\n{ORPHAN},x\n")
    (tmp_path / "link").symlink_to(root / "lidar")

    def ids(*args):
        run = subprocess.run([sys.executable, str(LAKEHOUSE / "nvidia_ingestion/withdrawn.py"), *map(str, args)],
                             cwd=tmp_path, capture_output=True, text=True)
        return run.returncode, sorted(run.stdout.splitlines())

    # marked, because the extraction scripts must not delete a zip on the word of a local list
    everything = sorted([*tracked_withdrawn(), f"{ORPHAN}\tlocal"])
    expect(ids() == (0, sorted(tracked_withdrawn())), "without a dataset: not the tracked list")
    # the lists belong to the dataset, also when only one part of it is extracted
    for start in (root, root / "lidar/lidar_top_360fov", "data/lidar", tmp_path / "link"):
        expect(ids(start) == (0, everything), f"{start}: {len(ids(start)[1])} ids instead of {len(everything)}")
    code, printed = ids(tmp_path / "not there")
    expect(code != 0 and not printed, "a dataset that does not exist was accepted")


def _dataset(root, index_has=()):
    """A four-clip copy: one current clip, one the index marks invalid, one withdrawn
    upstream but still indexed locally, and one whose files outlived its index row.
    `index_has` adds further index rows."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    indexed = [KEPT, INVALID, WITHDRAWN, *index_has]
    pq.write_table(
        pa.table({"clip_id": indexed, "chunk": [1] * len(indexed),
                  "clip_is_valid": [c != INVALID for c in indexed]}),
        root / "clip_index.parquet",
    )
    (root / "metadata").mkdir()
    pq.write_table(pa.table({"clip_id": [KEPT, WITHDRAWN]}), root / "metadata/data_collection.parquet")
    cam = root / "camera" / CAMERA / f"{CAMERA}.chunk_0001"
    lidar = root / "lidar" / "lidar_top_360fov" / "lidar_top_360fov.chunk_0001"
    cam.mkdir(parents=True)
    lidar.mkdir(parents=True)
    for clip in (KEPT, INVALID, WITHDRAWN, ORPHAN):
        (cam / f"{clip}.{CAMERA}.mp4").write_bytes(b"x" * 10)
        (cam / f"{clip}.{CAMERA}.timestamps.parquet").write_bytes(b"y" * 5)
    for clip in (KEPT, ORPHAN):
        (lidar / f"{clip}.lidar_top_360fov.parquet").write_bytes(b"z" * 7)
    labels = root / "labels" / "obstacle.offline"
    labels.mkdir(parents=True)
    with zipfile.ZipFile(labels / "obstacle.offline.chunk_0001.zip", "w") as archive:
        for clip in (KEPT, ORPHAN):
            buf = io.BytesIO()
            pq.write_table(
                pa.table({"timestamp_us": [0, 100_000], "track_id": [1, 1],
                          "center_x": [10.0, 10.0], "center_y": [0.0, 0.0]}), buf)
            archive.writestr(f"{clip}.obstacle.offline.parquet", buf.getvalue())
    (root / ".sky").mkdir()
    (root / ".sky" / f"{ORPHAN}.parquet").write_bytes(b"runner output, not dataset")
    return cam, lidar


def test_audit_finds_files_of_clips_outside_the_index(tmp_path, capsys):
    from nvidia_ingestion import audit_local_copy as tool

    cam, lidar = _dataset(tmp_path)
    report = tool.audit(str(tmp_path))
    flagged = {c: (r["reason"], r["files"], r["bytes"], r["archive_members"])
               for c, r in report["flagged"].items()}
    expect(
        flagged == {WITHDRAWN: (tool.WITHDRAWN, 2, 15, 0), ORPHAN: (tool.NOT_INDEXED, 3, 22, 1)},
        f"flagged {flagged}",
    )
    expect(report["clips_on_disk"] == 4 and report["index_clips"] == 3, f"{report}")
    expect(report["invalid_on_disk"] == 1, "clip_is_valid=false clip was not reported")
    expect(report["metadata_gaps"] == {"data_collection.parquet": 1}, f"{report['metadata_gaps']}")
    expect(report["archives"] == {"labels/obstacle.offline/obstacle.offline.chunk_0001.zip": 1},
           f"{report['archives']}")

    # half of this copy is flagged: that looks like a wrong index, so nothing is applied. No
    # list either: every program would skip the clips on it
    for options in ([], ["--apply", "delete"]):
        expect(tool.main(["--root", str(tmp_path), *options]) == 2, f"audit {options} went on")
        expect(not (tmp_path / ".withdrawn").exists(), f"audit {options} wrote the list")
        expect("pass --force" in capsys.readouterr().err, "the message does not say how to go on")
    expect(len(list(cam.iterdir())) == 8, "files were deleted despite the refusal")

    expect(tool.main(["--root", str(tmp_path), "--no-list"]) == 0, "a mere report was refused")
    expect(not (tmp_path / ".withdrawn").exists(), "--no-list wrote the list")

    # default: report and list only
    expect(tool.main(["--root", str(tmp_path), "--max-fraction", "0.5"]) == 0, "audit failed")
    with open(tmp_path / ".withdrawn" / "not_in_index.csv", newline="") as handle:
        listed = {row["clip_id"]: row["reason"] for row in csv.DictReader(handle)}
    expect(listed == {WITHDRAWN: tool.WITHDRAWN, ORPHAN: tool.NOT_INDEXED}, f"list: {listed}")
    expect(len(list(cam.iterdir())) == 8 and len(list(lidar.iterdir())) == 2, "audit changed files")
    expect("Nothing was changed" in capsys.readouterr().out, "the report does not say so")

    # a refusal leaves the list of an earlier audit as it was
    earlier = (tmp_path / ".withdrawn/not_in_index.csv").read_bytes()
    (cam / f"{UNTAGGED}.{CAMERA}.mp4").write_bytes(b"x")
    expect(tool.main(["--root", str(tmp_path)]) == 2, "audit went on")
    expect((tmp_path / ".withdrawn/not_in_index.csv").read_bytes() == earlier, "the list was changed")
    (cam / f"{UNTAGGED}.{CAMERA}.mp4").unlink()

    expect(tool.main(["--root", str(tmp_path), "--apply", "quarantine", "--force"]) == 0, "failed")
    left = sorted(p.name.split(".")[0] for p in cam.glob("*.mp4"))
    expect(left == sorted([KEPT, INVALID]), f"videos left: {left}")
    moved = tmp_path / ".quarantine" / "camera" / CAMERA / f"{CAMERA}.chunk_0001"
    expect(sorted(p.name.split(".")[0] for p in moved.glob("*.mp4")) == sorted([ORPHAN, WITHDRAWN]),
           "quarantine does not hold the moved videos")
    expect(not (lidar / f"{ORPHAN}.lidar_top_360fov.parquet").exists(), "orphan lidar file kept")
    after = tool.audit(str(tmp_path))
    expect(not after["loose_files"] and set(after["flagged"]) == {ORPHAN},
           f"after quarantine: {after['flagged']}")


# The tracked list also names the clips that no tagged release contains. The audit
# still has to check them against the index of this copy: the list covers only what
# somebody has already found, and it must not hide an index that is itself too old.
def test_audit_checks_the_index_for_clips_on_the_tracked_list(tmp_path, capsys):
    from nvidia_ingestion import audit_local_copy as tool

    cam, _ = _dataset(tmp_path)
    (cam / f"{UNTAGGED}.{CAMERA}.mp4").write_bytes(b"x" * 10)
    report = tool.audit(str(tmp_path))
    found = {c: (r["reason"], r["tracked"]) for c, r in report["flagged"].items()}
    expect(found == {WITHDRAWN: (tool.WITHDRAWN, True), ORPHAN: (tool.NOT_INDEXED, False),
                     UNTAGGED: (tool.NOT_INDEXED, True)}, f"flagged {found}")
    tool.print_report(report)
    expect("2 (1 on the tracked list, 1 not yet)" in capsys.readouterr().out, "no cross-check line")
    tool.write_list(str(tmp_path), report["flagged"])
    with open(tmp_path / ".withdrawn" / "not_in_index.csv", newline="") as handle:
        tracked = {row["clip_id"]: row["tracked"] for row in csv.DictReader(handle)}
    expect(tracked == {WITHDRAWN: "yes", ORPHAN: "no", UNTAGGED: "yes"}, f"list: {tracked}")

    # an index that still lists such a clip is the index of the first download
    older = tmp_path / "older"
    older.mkdir()
    cam, _ = _dataset(older, index_has=[UNTAGGED])
    (cam / f"{UNTAGGED}.{CAMERA}.mp4").write_bytes(b"x" * 10)
    report = tool.audit(str(older))
    expect(report["flagged"][UNTAGGED]["reason"] == tool.UNTAGGED, f"{report['flagged'][UNTAGGED]}")
    tool.print_report(report)
    expect("older than the tagged releases" in capsys.readouterr().out, "the old index is not named")


# With an index from before the last download, all clips of a new chunk looked withdrawn. In
# a copy of some size they are few, and the list was written.
def test_audit_does_not_flag_a_chunk_that_the_index_does_not_know(tmp_path, capsys):
    from nvidia_ingestion import audit_local_copy as tool

    cam, lidar = _dataset(tmp_path)
    new = [f"{n:08d}-0000-4000-8000-{n:012d}" for n in range(3)]
    fresh = lidar.with_name("lidar_top_360fov.chunk_0900.zip")
    with zipfile.ZipFile(fresh, "w") as archive:
        for clip in new:
            archive.writestr(f"{clip}.lidar_top_360fov.parquet", b"z")

    def run(*options):
        capsys.readouterr()
        return tool.main(["--root", str(tmp_path), "--max-fraction", "1", *options]), capsys.readouterr().err

    for options in ([], ["--apply", "delete"]):
        code, message = run(*options)
        expect(code == 2 and "1 chunk(s) on disk (chunk_0900)" in message, f"audit {options}: {code}, {message}")
        expect(not (tmp_path / ".withdrawn").exists() and len(list(cam.iterdir())) == 8, "it changed something")
    # the clips of a chunk are the same for every sensor, and few of them have labels: an
    # archive with no other clips than unknown ones is no reason to doubt the index
    with zipfile.ZipFile(tmp_path / "labels/obstacle.offline/obstacle.offline.chunk_0900.zip", "w") as archive:
        archive.writestr(f"{KEPT}.obstacle.offline.parquet", b"z")
    code, message = run()
    expect(code == 0, f"the index knows a clip of the chunk, and the audit refuses: {message}")
    (tmp_path / "labels/obstacle.offline/obstacle.offline.chunk_0900.zip").unlink()
    # the tracked list knows clips of many chunks, and says nothing about the index
    with zipfile.ZipFile(fresh, "a") as archive:
        archive.writestr(f"{UNTAGGED}.lidar_top_360fov.parquet", b"z")
    expect(run()[0] == 2 and run("--force")[0] == 0, "a clip on the tracked list hides the others, or no --force")
    # nor is a single file outside the chunks a reason
    fresh.unlink()
    (lidar.parent / f"{ORPHAN}.lidar_top_360fov.parquet").write_bytes(b"z")
    code, message = run()
    expect(code == 0, f"one stray file, and the audit refuses: {message}")


def _audit(root, capsys, *options):
    """Run the audit, where half of the few clips may be flagged: exit code, clips on the list
    afterwards, what it wrote to stderr."""
    from nvidia_ingestion import audit_local_copy as tool

    capsys.readouterr()
    code = tool.main(["--root", str(root), "--max-fraction", "1", *options])
    with open(root / ".withdrawn" / "not_in_index.csv", newline="") as handle:
        return code, {row["clip_id"] for row in csv.DictReader(handle)}, capsys.readouterr().err


# A directory that cannot be read is not one without files. Its clips have to stay on the
# list, or every program reads them again, and the exit code has to tell
def test_incomplete_audit_does_not_forget_flagged_clips(tmp_path, capsys, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    cam, lidar = _dataset(tmp_path)
    only_lidar = "44444444-4444-4444-4444-444444444444"
    (lidar / f"{only_lidar}.lidar_top_360fov.parquet").write_bytes(b"z")
    code, listed, _ = _audit(tmp_path, capsys)
    expect(code == 0 and listed == {WITHDRAWN, ORPHAN, only_lidar}, f"exit code {code}, list {listed}")

    # a directory without permission (simulated, because root may read everything)
    scandir = os.scandir

    def denied(path):
        if os.fspath(path) == str(lidar):
            raise PermissionError(13, "Permission denied", str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", denied)
    code, listed, message = _audit(tmp_path, capsys, "--apply", "quarantine")
    expect(listed == {WITHDRAWN, ORPHAN, only_lidar}, f"list after the incomplete audit: {listed}")
    expect(code == 1 and f"lidar/lidar_top_360fov/{lidar.name}: Permission denied" in message,
           f"exit code {code}, message: {message}")
    expect({p.name.split(".")[0] for p in cam.iterdir()} == {KEPT, INVALID}, "what was found was not moved")
    monkeypatch.setattr(os, "scandir", scandir)

    # an archive that cannot be opened, and a clip that the index lists by now
    for clip in (ORPHAN, only_lidar):
        (lidar / f"{clip}.lidar_top_360fov.parquet").unlink()
    archive = tmp_path / "labels/obstacle.offline/obstacle.offline.chunk_0001.zip"
    archive.write_bytes(archive.read_bytes()[:100])
    pq.write_table(pa.table({"clip_id": [KEPT, INVALID, WITHDRAWN, only_lidar]}), tmp_path / "clip_index.parquet")
    code, listed, message = _audit(tmp_path, capsys)
    expect(code == 1 and archive.name in message, f"exit code {code}, message: {message}")
    expect(listed == {WITHDRAWN, ORPHAN}, f"list after the incomplete audit: {listed}")

    # everything can be read: the list holds what is there, and nothing else
    archive.unlink()
    code, listed, message = _audit(tmp_path, capsys)
    expect(code == 1 and "labels/obstacle.offline: empty" in message, f"exit code {code}, message: {message}")
    archive.parent.rmdir()
    archive.parent.parent.rmdir()
    code, listed, message = _audit(tmp_path, capsys)
    expect(code == 0 and listed == set() and "INCOMPLETE" not in message, f"exit code {code}, list {listed}")


def test_audit_of_an_unmounted_copy_keeps_the_list(tmp_path, capsys):
    _dataset(tmp_path)
    _, before, _ = _audit(tmp_path, capsys)
    expect(before == {WITHDRAWN, ORPHAN}, f"list {before}")
    away = tmp_path / ".away"           # hidden directories are not searched
    away.mkdir()
    for name in ("camera", "lidar", "labels"):
        (tmp_path / name).rename(away / name)
    code, listed, message = _audit(tmp_path, capsys)
    expect(code == 1 and "no file of any clip" in message and listed == before,
           f"no directories: exit code {code}, list {listed}, message: {message}")
    # one disk is back, the mount point of another is empty
    (away / "lidar").rename(tmp_path / "lidar")
    (tmp_path / "camera").mkdir()
    code, listed, message = _audit(tmp_path, capsys)
    expect(code == 1 and "camera: empty" in message and listed == before,
           f"an empty mount point: exit code {code}, list {listed}, message: {message}")


def test_audit_needs_the_index(tmp_path):
    pytest.importorskip("pyarrow")
    from nvidia_ingestion import audit_local_copy as tool

    with pytest.raises(FileNotFoundError, match="clip_index.parquet"):
        tool.audit(str(tmp_path))


def test_conflict_runner_skips_listed_clips(tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    from nvidia_ingestion import audit_local_copy as tool

    _dataset(tmp_path)
    tool.main(["--root", str(tmp_path), "--force"])
    run = subprocess.run(
        [sys.executable, str(LAKEHOUSE / "planning" / "conflict_runner.py")],
        env={**os.environ, "NFS_ROOT": str(tmp_path)}, capture_output=True, text=True,
    )
    assert run.returncode == 0, run.stderr
    scored = pq.read_table(tmp_path / ".conflict" / "conflict_shard_00_of_01.parquet").to_pylist()
    expect([r["clip_id"] for r in scored] == [KEPT], f"conflict scores for {scored}")
    expect("skipped 1 clip(s)" in run.stdout, run.stdout)


def test_sky_runner_skips_listed_clips_and_forgets_their_values(tmp_path):
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    pytest.importorskip("pyarrow")
    from nvidia_ingestion import sky_brightness_runner as runner

    cam = tmp_path / "camera" / CAMERA / f"{CAMERA}.chunk_0001"
    cam.mkdir(parents=True)
    for clip in (KEPT, ORPHAN):
        writer = cv2.VideoWriter(str(cam / f"{clip}.{CAMERA}.mp4"),
                                 cv2.VideoWriter_fourcc(*"mp4v"), 30, (64, 48))
        for _ in range(5):
            writer.write(np.full((48, 64, 3), 180, np.uint8))
        writer.release()
    expect(set(runner.run(str(tmp_path), workers=1)) == {KEPT, ORPHAN}, "first run incomplete")
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn" / "not_in_index.csv").write_text(f"clip_id\n{ORPHAN}\n")
    expect(set(runner.run(str(tmp_path), workers=1)) == {KEPT}, "the listed clip kept its value")
    expect(set(runner.read_existing(runner.out_path(str(tmp_path)))) == {KEPT}, "stale row on disk")


def _ego_file(root, clip, chunk="0001", rows=20):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    directory = root / "labels" / "egomotion" / f"egomotion.chunk_{chunk}"
    directory.mkdir(parents=True, exist_ok=True)
    steps = list(range(rows))
    pq.write_table(
        pa.table({"timestamp": [i * 100_000 for i in steps], "x": [float(i) for i in steps],
                  "y": [0.0] * rows, "z": [0.0] * rows, "qx": [0.0] * rows, "qy": [0.0] * rows,
                  "qz": [0.0] * rows, "qw": [1.0] * rows, "vx": [10.0] * rows, "vy": [0.0] * rows,
                  "vz": [0.0] * rows, "ax": [0.0] * rows, "ay": [0.0] * rows, "az": [0.0] * rows,
                  "curvature": [0.0] * rows}),
        directory / f"{clip}.egomotion.parquet",
    )


# The 300-clip evaluation slice named six clips that no tagged release contains: the
# evaluation lists and loads clips from the files on disk and never saw the index.
def test_evaluation_adapter_does_not_serve_removed_clips(tmp_path, evaluation, monkeypatch):
    pytest.importorskip("pyarrow")
    import adapters

    for clip in (KEPT, ORPHAN, UNTAGGED):
        _ego_file(tmp_path, clip)
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn" / "not_in_index.csv").write_text(f"clip_id\n{ORPHAN}\n")
    monkeypatch.setattr(adapters.NvidiaAdapter, "_CLIP_CACHE", str(tmp_path / "clip_list.json"))

    adapter = adapters.NvidiaAdapter(str(tmp_path))
    expect(list(adapter.list_clips()) == [KEPT], f"listed {adapter.list_clips()}")
    expect(json.loads((tmp_path / "clip_list.json").read_text())
           == {os.path.realpath(tmp_path): sorted([KEPT, ORPHAN, UNTAGGED])},
           "the cache no longer holds what is on disk")
    # a clip list from elsewhere (a manifest, --clips-file) can still name them
    expect(adapter.load(ORPHAN) is None and adapter.load(UNTAGGED) is None,
           "a removed clip was loaded because a list named it")
    expect(adapter.load(KEPT) is not None, "the current clip was not loaded")
    # served from the cache on the next call, and still filtered
    expect(list(adapters.NvidiaAdapter(str(tmp_path)).list_clips()) == [KEPT], "cache hit is unfiltered")


def test_slice_planning_leaves_out_removed_clips(tmp_path):
    index = {f"{i:08d}-0000-4000-8000-000000000000": f"/data/camera/{CAMERA}/{CAMERA}.chunk_0007/x.mp4"
             for i in range(6)}
    index[UNTAGGED] = f"/data/camera/{CAMERA}/{CAMERA}.chunk_0007/y.mp4"
    index[ORPHAN] = f"/data/camera/{CAMERA}/{CAMERA}.chunk_0007/z.mp4"
    (tmp_path / "index.json").write_text(json.dumps(index))
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn" / "not_in_index.csv").write_text(f"clip_id\n{ORPHAN}\n")

    def plan(*extra):
        run = subprocess.run(
            [sys.executable, str(LAKEHOUSE / "evaluation" / "cluster" / "plan_slice.py"),
             "--chunks", "1", "--per-chunk", "6", "--index", str(tmp_path / "index.json"),
             "--out", str(tmp_path / "manifest.json"), *extra],
            capture_output=True, text=True,
        )
        assert run.returncode == 0, run.stderr
        return json.loads((tmp_path / "manifest.json").read_text()), run.stdout

    # eight clips on disk, six wanted: without the filter the removed ones can be drawn
    manifest, out = plan()
    expect(UNTAGGED not in manifest["clips"] and len(manifest["clips"]) == 6, f"{manifest['clips']}")
    expect("left out 1 clip(s)" in out, out)
    manifest, out = plan("--dataset-root", str(tmp_path))
    expect(not {UNTAGGED, ORPHAN} & set(manifest["clips"]), f"{manifest['clips']}")
    expect(manifest["clips_by_chunk"]["0007"] == manifest["clips"] and "left out 2 clip(s)" in out, out)


@pytest.mark.parametrize("scores", [True, False], ids=["scores", "no-scores"])
def test_the_demo_wall_forgets_clips_withdrawn_after_their_extraction(tmp_path, monkeypatch, capsys, scores):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "demo_wall"))
    import build_media

    library = tmp_path / "manifest.json"
    library.write_text(json.dumps({"clips": [{"id": c} for c in (KEPT, WITHDRAWN, ORPHAN)]}))
    (tmp_path / "dataset/.withdrawn").mkdir(parents=True)
    (tmp_path / "dataset/.withdrawn/not_in_index.csv").write_text(f"clip_id\n{ORPHAN}\n")
    if scores:
        pq.write_table(pa.table({"clip_id": [KEPT], "difficulty_camera": [0.5], "sensor_covered": [True],
                                 "conflict": [0.4], "camera": [0.3], "gold": [True]}),
                       tmp_path / "wall_scores.parquet")
    monkeypatch.setattr(build_media, "CLIPS_MANIFEST", library)
    monkeypatch.setattr(build_media, "USER_DATA", tmp_path)
    monkeypatch.setattr(build_media, "NFS", tmp_path / "dataset")
    build_media.annotate_clips()
    clips = json.loads(library.read_text())["clips"]
    expect([(c["id"], c.get("difficulty")) for c in clips] == [(KEPT, 0.5 if scores else None)], f"{clips}")
    expect("took out 2 clip(s)" in capsys.readouterr().out, "the run does not say what it left out")
