"""The parts of the BEVFusion runner that do not need a GPU: which frames are
paired, and what a shard file looks like."""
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
