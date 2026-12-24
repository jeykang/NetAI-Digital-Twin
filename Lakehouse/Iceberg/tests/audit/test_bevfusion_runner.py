"""The parts of the BEVFusion runner that do not need a GPU: which frames are
paired, what a shard file looks like, and what a run does to the scores already in it."""
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from .contracts import LAKEHOUSE, expect

FRAME_US = 33_333


@pytest.fixture
def runner(monkeypatch):
    pytest.importorskip("cv2")
    pytest.importorskip("numpy")
    pytest.importorskip("pyarrow")
    # the runner imports its sibling module by its bare name, as in the container
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "bevfusion"))
    import runner

    return runner


def _frames(n, start=0, skip=()):
    return [(start + i * FRAME_US, i) for i in range(n) if i not in skip]


# Review finding: a shard that began with an unscorable clip lost its statistics columns
def test_shard_keeps_every_column_when_the_first_clip_was_not_scored(runner, tmp_path):
    import pyarrow.parquet as pq

    neutral = {"clip_id": "no-lidar", **runner.perception_score_from_detections([]),
               "shard_id": 0, "scored_at": "t"}
    scored = {"clip_id": "scored", "shard_id": 0, "scored_at": "t",
              **runner.perception_score_from_detections(
                  [{"n_detections": 3, "max_conf": 0.5, "class_counts": {"car": 3}},
                   {"n_detections": 5, "max_conf": 0.7, "class_counts": {"car": 4, "bus": 1}}])}
    expect(set(neutral) == set(scored), f"row keys differ: {set(neutral) ^ set(scored)}")
    out = tmp_path / "bevfusion_shard_00_of_01.parquet"
    runner.write_shard([neutral, scored], out)
    table = pq.read_table(out)
    expect(table.schema.equals(runner.SHARD_SCHEMA), f"shard schema: {table.schema}")
    rows = {r["clip_id"]: r for r in table.to_pylist()}
    expect(rows["no-lidar"]["mean_max_conf"] is None and rows["no-lidar"]["n_frames_sampled"] == 0,
           f"unscored row: {rows['no-lidar']}")
    expect(abs(rows["scored"]["mean_max_conf"] - 0.6) < 1e-6, f"scored row: {rows['scored']}")
    expect(not list(tmp_path.glob("*.tmp")), "a temporary file was left behind")

    # a shard written by the old code, without the statistics, can still be extended
    legacy = {"clip_id": "old", "perception_score": 0.5, "shard_id": 0, "scored_at": "t"}
    runner.write_shard([legacy, scored], out)
    expect(pq.read_table(out).num_rows == 2, "legacy row was rejected")


# Review finding: a dropped frame shifted every later camera/lidar pairing
def test_each_moment_pairs_the_spin_with_the_frames_taken_closest_to_it(runner):
    spins = [100_000 * k for k in range(200)]             # 10 Hz for 20 s
    cams = {"front": _frames(600), "left": _frames(600, start=5_000)}
    spin_idx, frame_idx = runner.plan_samples(10, spins, cams)
    expect(len(spin_idx) == 10 and all(len(v) == 10 for v in frame_idx.values()),
           f"moments: {len(spin_idx)}, frames: { {k: len(v) for k, v in frame_idx.items()} }")
    for k, spin in enumerate(spin_idx):
        for sensor, pairs in cams.items():
            taken = dict((i, t) for t, i in pairs)[frame_idx[sensor][k]]
            expect(abs(taken - spins[spin]) <= FRAME_US / 2 + 1,
                   f"{sensor}: frame at {taken} paired with the spin at {spins[spin]}")


def test_a_moment_one_camera_cannot_serve_is_dropped_for_all(runner):
    spins = [100_000 * k for k in range(10)]              # 0 .. 0.9 s
    gap = {i for i in range(30) if 150_000 < i * FRAME_US < 450_000}   # left camera lost 0.3 s
    cams = {"front": _frames(30), "left": _frames(30, skip=gap)}
    spin_idx, frame_idx = runner.plan_samples(10, spins, cams)
    expect(3 not in spin_idx and len(spin_idx) < 10, f"spins used: {spin_idx}")
    expect(len(frame_idx["front"]) == len(frame_idx["left"]) == len(spin_idx), "lists differ in length")
    # the streams only overlap from the later start to the earlier end
    late = {"front": _frames(30), "left": _frames(15, start=500_000)}
    spin_idx, _ = runner.plan_samples(10, spins, late)
    expect(spin_idx == [5, 6, 7, 8, 9], f"spins outside the shared window were used: {spin_idx}")
    expect(runner.plan_samples(10, spins, {"front": _frames(30, start=5_000_000)})[0] == [],
           "streams without a shared window were paired")


def test_position_fallback_and_decoding_keep_the_streams_aligned(runner, tmp_path):
    import cv2
    import numpy as np

    spin_idx, frame_idx = runner.plan_samples_by_index(4, 200, {"front": 600, "left": 300})
    expect(spin_idx == [0, 66, 133, 199] and frame_idx == {"front": [0, 200, 399, 599],
                                                            "left": [0, 100, 199, 299]},
           f"{spin_idx} {frame_idx}")
    expect(runner.plan_samples_by_index(4, 0, {"front": 600})[0] == [], "planned without lidar")

    video = tmp_path / "clip.mp4"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 30, (64, 48))
    for level in (10, 60, 110, 160, 210):
        writer.write(np.full((48, 64, 3), level, np.uint8))
    writer.release()
    frames = runner.extract_camera_frames(str(video), [0, 99, 4])
    expect(len(frames) == 3 and frames[1] is None, "an undecodable frame changed the positions")
    expect(frames[0] is not None and frames[2] is not None
           and abs(int(frames[0].mean()) - 10) < 8 and abs(int(frames[2].mean()) - 210) < 8,
           "the decoded frames are not the requested ones")
    expect(runner.decode_lidar_frames(str(tmp_path / "missing.parquet"), [0, 1]) == [None, None],
           "a missing lidar file did not yield placeholders")


def test_frame_times_come_from_the_sidecar(runner, tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    video = tmp_path / "clip.camera_front_wide_120fov.mp4"
    expect(runner.camera_frame_times(str(video)) is None, "times without a sidecar")
    pq.write_table(pa.table({"timestamp": [66_666, 0, 33_333], "frame_index": [2, 0, 1]}),
                   tmp_path / "clip.camera_front_wide_120fov.timestamps.parquet")
    expect(runner.camera_frame_times(str(video)) == [(0, 0), (33_333, 1), (66_666, 2)],
           f"{runner.camera_frame_times(str(video))}")
    lidar = tmp_path / "clip.lidar_top_360fov.parquet"
    pq.write_table(pa.table({"spin_start_timestamp": [0, 100_000],
                             "spin_end_timestamp": [100_000, 200_000]}), lidar)
    expect(runner.lidar_spin_times(str(lidar)) == [50_000, 150_000], "spin times are not mid-sweep")


def test_listed_clips_are_excluded(runner, tmp_path):
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn" / "not_in_index.csv").write_text("clip_id,reason\norphan,x\n")
    tracked = LAKEHOUSE / "nvidia_ingestion" / "withdrawn_clips.csv"
    excluded = runner.load_excluded(str(tmp_path), [str(tracked)])
    expect("orphan" in excluded and "a87729de-9b43-4e2c-834c-4695ae82c8e4" in excluded,
           f"excluded: {excluded}")
    expect(runner.load_excluded(str(tmp_path / "nowhere")) == set(), "no lists, yet clips excluded")


SHARD = "bevfusion_shard_00_of_01.parquet"


@pytest.fixture
def score(runner, monkeypatch, tmp_path):
    """Run the runner's main() over `clips` with stand-ins for the model and the sensor
    files. Returns the clips it worked on. `unreadable` clips have no lidar file;
    `stop_after` interrupts the run when that many clips have been worked on."""
    import numpy as np

    monkeypatch.setitem(sys.modules, "torch",
                        SimpleNamespace(cuda=SimpleNamespace(set_device=lambda gpu: None)))
    monkeypatch.setitem(sys.modules, "mmdet3d", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "mmdet3d.apis",
                        SimpleNamespace(init_model=lambda *args, **kwargs: None))
    monkeypatch.setattr(runner, "lidar_spin_times", lambda path: [0, 100_000, 200_000, 300_000])
    monkeypatch.setattr(runner, "camera_frame_times", lambda path: _frames(12))
    monkeypatch.setattr(runner, "decode_lidar_frames",
                        lambda path, indices: [np.zeros((1, 3), np.float32)] * len(indices))
    monkeypatch.setattr(runner, "extract_camera_frames",
                        lambda path, indices: [np.zeros((4, 4, 3), np.uint8)] * len(indices))
    monkeypatch.setattr(runner, "run_frame", lambda model, points, images, score_thr: {
        "n_detections": 3, "max_conf": 0.9, "class_counts": {"car": 3}})

    def run(clips, *options, unreadable=(), stop_after=None):
        worked_on = []

        def find(root, clip):
            if len(worked_on) == stop_after:
                raise KeyboardInterrupt
            worked_on.append(clip)
            cams = {sensor: f"{clip}.{sensor}.mp4" for sensor in runner.CAMERA_SENSORS}
            return cams, None if clip in unreadable else f"{clip}.parquet"

        monkeypatch.setattr(runner, "find_files_for_clip", find)
        listed = tmp_path / "clips.csv"
        listed.write_text("clip_id\n" + "".join(f"{c}\n" for c in clips))
        monkeypatch.setattr(sys, "argv", [
            "runner.py", "--clip-list", str(listed), "--checkpoint", "x", "--config", "x",
            "--output-dir", str(tmp_path), "--nfs-root", str(tmp_path / "nfs"), *options])
        runner.main()
        return worked_on

    return run


def _complete(clip):
    """A row from before the settings were stored with it."""
    return {"clip_id": clip, "n_frames_sampled": 10, "mean_n_detections": 9.0,
            "std_n_detections": 1.0, "mean_max_conf": 0.4, "std_max_conf": 0.1,
            "class_diversity": 0.5, "driving_obj_count": 8.0, "perception_score": 0.31,
            "shard_id": 0, "scored_at": "2026-06-20T00:00:00"}


def _score_only(clip, value=0.31):
    """The same from a shard that began with an unscorable clip: the first runner took
    the columns from the first row, so all rows of that shard lost the others."""
    return {"clip_id": clip, "perception_score": value, "shard_id": 0,
            "scored_at": "2026-06-20T00:00:00"}


def _write(tmp_path, rows):
    import pyarrow as pa
    import pyarrow.parquet as pq

    pq.write_table(pa.Table.from_pylist(rows), tmp_path / SHARD)


def _rows(tmp_path):
    import pyarrow.parquet as pq

    return {r["clip_id"]: r for r in pq.read_table(tmp_path / SHARD).to_pylist()}


def _earlier_and_new(tmp_path):
    """How many rows hold the score of the earlier run (0.31), how many the new one."""
    scores = [round(r["perception_score"] or 0, 3) for r in _rows(tmp_path).values()]
    return scores.count(0.31), scores.count(0.055)


@pytest.mark.parametrize("stored", [_complete, _score_only])
def test_a_run_that_ends_early_keeps_every_stored_score(score, tmp_path, capsys, stored):
    clips = [f"clip-{i:03d}" for i in range(120)]
    _write(tmp_path, [stored(c) for c in clips])
    with pytest.raises(KeyboardInterrupt):
        score(clips, stop_after=60)
    expect(_earlier_and_new(tmp_path) == (70, 50),
           f"(earlier, new) scores after an interruption: {_earlier_and_new(tmp_path)} of 120")
    # carrying on scores the rest, and nothing twice
    worked_on = score(clips)
    expect(worked_on == clips[50:], f"{len(worked_on)} clips were scored after the interruption")
    expect(_earlier_and_new(tmp_path) == (0, 120), f"(earlier, new) at the end: {_earlier_and_new(tmp_path)}")
    expect("still come from" not in capsys.readouterr().out, "old scores reported although none is left")


@pytest.mark.parametrize("stored", [_complete, _score_only])
@pytest.mark.parametrize("options", [["--max-clips", "5"], ["--max-clips", "5", "--no-resume"]])
def test_a_limited_run_leaves_the_other_scores_alone(score, tmp_path, capsys, options, stored):
    clips = [f"clip-{i:03d}" for i in range(120)]
    _write(tmp_path, [stored(c) for c in clips])
    score(clips, *options)
    expect(_earlier_and_new(tmp_path) == (115, 5), f"(earlier, new) scores: {_earlier_and_new(tmp_path)}")
    out = capsys.readouterr().out
    expect("115 of them still come from another camera/lidar pairing" in out,
           f"the run does not say how many old scores are left: {out}")


@pytest.mark.parametrize("stored", [_complete, _score_only])
def test_a_shorter_clip_list_leaves_the_other_scores_alone(score, tmp_path, stored):
    _write(tmp_path, [stored(f"clip-{i:03d}") for i in range(20)])
    score(["clip-003", "clip-new"])
    expect(_earlier_and_new(tmp_path) == (19, 2),
           f"(earlier, new) scores: {_earlier_and_new(tmp_path)}, 20 were stored and 2 listed")


def test_scores_made_another_way_are_scored_again(score, runner, tmp_path):
    score(["a", "b"], "--frames-per-clip", "3", "--score-thr", "0.05")
    row = _rows(tmp_path)["a"]
    expect((row["pairing_version"], row["frames_per_clip"], row["score_thr"])
           == (runner.PAIRING_VERSION, 3, 0.05), f"settings stored with the score: {row}")
    same = ["--frames-per-clip", "3", "--score-thr", "0.05"]
    expect(score(["a", "b"], *same) == [], "an up-to-date score was made again")
    expect(score(["a", "b"], *same, "--no-resume") == ["a", "b"], "--no-resume skipped clips")
    expect(score(["a", "b"], "--frames-per-clip", "2", "--score-thr", "0.05") == ["a", "b"],
           "scores with another number of frames were kept")
    expect(score(["a", "b"], "--frames-per-clip", "2", "--score-thr", "0.4") == ["a", "b"],
           "scores with another threshold were kept")
    # a row from a run that paired the streams by their position in the files
    rows = _rows(tmp_path)
    rows["a"]["pairing_version"] = 1
    _write(tmp_path, list(rows.values()))
    expect(score(["a", "b"], "--frames-per-clip", "2", "--score-thr", "0.4") == ["a"],
           "a score from another pairing was kept, or a current one was not")


def test_a_clip_that_cannot_be_read_keeps_its_score_and_never_gets_an_invented_one(score, tmp_path):
    _write(tmp_path, [_complete("scored-before"), _score_only("never-scored", 0.5)])
    clips = ["scored-before", "never-scored", "new"]
    score(clips, unreadable=clips)
    rows = _rows(tmp_path)
    expect(rows["scored-before"]["mean_max_conf"] == 0.4 and rows["scored-before"]["score_thr"] is None,
           f"a stored score was lost to a failed attempt: {rows['scored-before']}")
    # Gold counts a clip with a perception score as one whose sensor data were looked at
    for clip in ("never-scored", "new"):
        expect(rows[clip]["n_frames_sampled"] == 0 and rows[clip]["perception_score"] is None,
               f"{clip} has a score although nothing could be read: {rows[clip]}")
    expect(score(clips) == clips and _earlier_and_new(tmp_path) == (0, 3),
           "a clip that failed was not tried again")


def test_a_failed_attempt_keeps_a_score_that_lost_its_statistics(score, tmp_path):
    clips = ["never-scored", "a", "b"]
    _write(tmp_path, [_score_only(c, v) for c, v in zip(clips, (0.5, 0.31, 0.62))])
    score(["a"], unreadable=["a"])
    kept = {c: r["perception_score"] for c, r in _rows(tmp_path).items()}
    expect(kept == {"never-scored": None, "a": 0.31, "b": 0.62}, f"scores: {kept}")
    expect(score(clips) == clips, "rows without statistics count as done")


def test_only_withdrawn_clips_leave_the_file(score, tmp_path):
    score(["kept", "listed-again", "withdrawn"])
    (tmp_path / "nfs" / ".withdrawn").mkdir(parents=True)
    (tmp_path / "nfs" / ".withdrawn" / "gone.csv").write_text("clip_id\nwithdrawn\n")
    worked_on = score(["listed-again", "withdrawn"], "--no-resume")
    expect(worked_on == ["listed-again"] and set(_rows(tmp_path)) == {"kept", "listed-again"},
           f"worked on {worked_on}, rows {sorted(_rows(tmp_path))}")


def test_a_shard_that_cannot_be_read_is_not_overwritten(score, tmp_path):
    (tmp_path / SHARD).write_bytes(b"PAR1 the first half of a file")
    score(["a"])
    aside = list(tmp_path.glob(f"{SHARD}.unreadable-*"))
    expect(len(aside) == 1 and aside[0].read_bytes() == b"PAR1 the first half of a file",
           f"the unreadable file is gone: {sorted(p.name for p in tmp_path.iterdir())}")
    expect(set(_rows(tmp_path)) == {"a"}, "no new file was started")


def test_an_unscorable_clip_does_not_postpone_the_checkpoint(score, tmp_path):
    clips = [f"clip-{i:03d}" for i in range(60)]
    with pytest.raises(KeyboardInterrupt):
        score(clips, unreadable=[clips[49]], stop_after=55)
    expect((tmp_path / SHARD).exists() and len(_rows(tmp_path)) == 50, "nothing was saved after 50 clips")


def test_one_moment_per_clip_is_possible(score, runner, tmp_path):
    expect(runner.sample_frame_indices(1, 200) == [0], "one moment out of many")
    score(["a"], "--frames-per-clip", "1")
    expect(_rows(tmp_path)["a"]["n_frames_sampled"] == 1, f"{_rows(tmp_path)['a']}")
    with pytest.raises(SystemExit):
        score(["a"], "--frames-per-clip", "0")


def test_the_launcher_passes_no_resume_on(tmp_path):
    """run_cascade.sh with a stand-in for docker that only writes its arguments down."""
    log = tmp_path / "docker.log"
    docker = tmp_path / "docker"
    docker.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{log}"\n')
    docker.chmod(0o755)

    def launch(*args, **env):
        log.write_text("")
        done = subprocess.run(["bash", str(LAKEHOUSE / "bevfusion" / "run_cascade.sh"), *args],
                              env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", **env},
                              capture_output=True, text=True)
        return done.returncode, log.read_text()

    code, calls = launch()
    expect(code == 0 and calls.count(" --resume ") == 2 and "--no-resume" not in calls,
           f"default run: exit {code}, {calls}")
    expect(calls.count("--clip-list /work/cohort/cascade_cohort.csv") == 2
           and calls.count("--frames-per-clip 20 --score-thr 0.05") == 2, f"defaults changed: {calls}")
    code, calls = launch("--no-resume", "other.csv", N="5")
    expect(code == 0 and calls.count(" --no-resume ") == 2 and " --resume " not in calls,
           f"--no-resume did not reach the runner: {calls}")
    expect(calls.count("--clip-list /work/cohort/other.csv") == 2
           and calls.count("--frames-per-clip 5 ") == 2, f"cohort or N did not reach the runner: {calls}")
    code, calls = launch("--no-resum")
    expect(code != 0 and calls == "", f"a mistyped option started a run: exit {code}, {calls}")


def test_the_launcher_says_how_the_scores_get_to_gold(tmp_path):
    """The containers write next to the folder that Gold reads. The command that the launcher
    prints for the step in between has to work as it is."""
    tree = tmp_path / "somebody's checkout"
    (tree / "bevfusion").mkdir(parents=True)
    shutil.copy(LAKEHOUSE / "bevfusion" / "run_cascade.sh", tree / "bevfusion")
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\n")
    docker.chmod(0o755)
    run = subprocess.run(["bash", str(tree / "bevfusion" / "run_cascade.sh")], capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    command = [line for line in run.stdout.splitlines() if " cp " in line]
    expect(run.returncode == 0 and len(command) == 1, f"exit {run.returncode}: {run.stdout}")

    dataset = tree / "netai-e2e/nvidia-physicalai-av-subset"
    (dataset / ".perception_bevfusion").mkdir(parents=True)
    names = ["bevfusion_shard_00_of_02.parquet", "bevfusion_shard_01_of_02.parquet"]
    for name in names:
        (dataset / ".perception_bevfusion" / name).write_text("new")
    subprocess.run(["bash", "-c", command[0]], check=True, cwd=tmp_path)
    copied = {p.name: p.read_text() for p in (dataset / ".perception").iterdir()}
    expect(copied == dict.fromkeys(names, "new"), f"Gold would find {copied}")


@pytest.mark.parametrize("fault", [None, "insufficient", "no verdict", "no shards", "still running"])
def test_a_validation_without_a_result_does_not_look_like_one(tmp_path, fault):
    """finish_validation.sh said "verdict written" whatever had happened before. Exit code 1 of
    the analysis is no failure: it stands for "insufficient" too."""
    pa, pq = pytest.importorskip("pyarrow"), pytest.importorskip("pyarrow.parquet")
    validation = tmp_path / "Iceberg/bevfusion/validation"
    validation.mkdir(parents=True)
    script = (LAKEHOUSE / "bevfusion/validation/finish_validation.sh").read_text()
    (validation / "finish.sh").write_text(script.replace("/tmp/val_gpu", f"{tmp_path}/val_gpu"))
    (validation / "VERDICT.txt").write_text("of an earlier run")
    for shard in (0, 1):
        if fault != "still running" or shard == 0:
            (tmp_path / f"val_gpu{shard}.log").write_text(f"ALL_DONE_SHARD_{shard}\n")
        for n in (10, 20, 40):
            if fault != "no shards" or n != 40:
                (validation / f"n{n}").mkdir(exist_ok=True)
                pq.write_table(pa.table({"clip_id": [f"{shard}"]}), validation / f"n{n}/{shard}.parquet")
    said = {None: "VERDICT: N=10 sufficient", "insufficient": "VERDICT: N=10 insufficient"}.get(fault, "Traceback")
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, text in {"docker": f"echo '{said}'; exit {int(fault is not None)}", "sleep": "exit 0",
                       "python3": f"exec '{sys.executable}' \"$@\""}.items():
        (tools / name).write_text(f"#!/bin/sh\n{text}\n")
        (tools / name).chmod(0o755)
    run = subprocess.run(["bash", str(validation / "finish.sh")], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
    verdict = (validation / "VERDICT.txt").read_text()
    if fault in (None, "insufficient"):
        expect(run.returncode == 0 and verdict == said + "\n", f"exit {run.returncode}, {verdict}: {run.stderr}")
    else:
        expect(run.returncode == 1 and verdict == "of an earlier run" and "verdict written" not in run.stdout
               and "is not from this run" in run.stderr, f"exit {run.returncode}, {verdict}: {run.stdout}")
    expect(not (validation / "VERDICT.tmp").exists(), "a temporary file is left")
