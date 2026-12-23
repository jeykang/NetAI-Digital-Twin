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

    # default: report and list only
    expect(tool.main(["--root", str(tmp_path)]) == 0, "audit failed")
    with open(tmp_path / ".withdrawn" / "not_in_index.csv", newline="") as handle:
        listed = {row["clip_id"]: row["reason"] for row in csv.DictReader(handle)}
    expect(listed == {WITHDRAWN: tool.WITHDRAWN, ORPHAN: tool.NOT_INDEXED}, f"list: {listed}")
    expect(len(list(cam.iterdir())) == 8 and len(list(lidar.iterdir())) == 2, "audit changed files")
    expect("Nothing was changed" in capsys.readouterr().out, "the report does not say so")

    # half of this copy is flagged: that looks like a wrong index, so nothing is applied
    expect(tool.main(["--root", str(tmp_path), "--apply", "delete"]) == 2, "applied anyway")
    expect(len(list(cam.iterdir())) == 8, "files were deleted despite the refusal")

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


def test_audit_needs_the_index(tmp_path):
    pytest.importorskip("pyarrow")
    from nvidia_ingestion import audit_local_copy as tool

    with pytest.raises(FileNotFoundError, match="clip_index.parquet"):
        tool.audit(str(tmp_path))


def test_conflict_runner_skips_listed_clips(tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    from nvidia_ingestion import audit_local_copy as tool

    _dataset(tmp_path)
    tool.main(["--root", str(tmp_path)])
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
