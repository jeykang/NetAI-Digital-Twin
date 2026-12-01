import sys
import types
import zipfile

import pytest

from .contracts import expect


def video(path, intensities):
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 30, (64, 64))
    if not writer.isOpened():
        pytest.skip("MP4 encoder unavailable")
    try:
        for level in intensities:
            writer.write(np.full((64, 64, 3), level, dtype=np.uint8))
    finally:
        writer.release()


# Audit regression M12
def test_unreadable_augmentation_is_ineligible(tmp_path, monkeypatch):
    # The gate itself and both decode paths are real. No detector weights are needed.
    detector_module = types.ModuleType("ultralytics")
    detector_module.YOLO = object
    monkeypatch.setitem(sys.modules, "ultralytics", detector_module)
    pytest.importorskip("cv2")
    from cosmos_augmentation import safety

    day, aug = tmp_path / "day.mp4", tmp_path / "fog.mp4"
    video(day, [240] * 100)
    aug.write_bytes(b"incomplete mp4")
    monkeypatch.setattr(safety, "_ndet", lambda *args: (2, 0.8))
    result = safety.hallucination_gate(str(day), str(aug))
    expect(
        not (result["passed"] and result["harder"]),
        "unreadable variant qualified for retention",
    )


@pytest.mark.parametrize("sensor", ["frame", "timestamp", "lidar"])
# Audit regression M14
def test_observations_are_bounded_by_capture_time(tmp_path, evaluation, sensor):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from adapters import NvidiaSensorReader

    camera = "camera_front_wide_120fov"
    reader = NvidiaSensorReader(str(tmp_path), "clip", "0001", 130_000)
    if sensor == "lidar":
        draco = pytest.importorskip("DracoPy")
        np = pytest.importorskip("numpy")
        directory = tmp_path / "lidar/lidar_top_360fov/lidar_top_360fov.chunk_0001"
        directory.mkdir(parents=True)
        points = np.array([[10.0, 0.0, 1.0], [11.0, 1.0, 1.0], [12.0, 2.0, 1.0]])
        pq.write_table(
            pa.table(
                {
                    "spin_start_timestamp": [140_000],
                    "draco_encoded_pointcloud": [draco.encode(points)],
                }
            ),
            directory / "clip.lidar_top_360fov.parquet",
        )
        expect(
            reader.lidar(130_000) is None, "a future-only LiDAR sweep entered history"
        )
    else:
        directory = tmp_path / "camera" / camera / (camera + ".chunk_0001")
        directory.mkdir(parents=True)
        video(directory / ("clip." + camera + ".mp4"), [0, 255])
        pq.write_table(
            pa.table({"timestamp": [100_000, 140_000], "frame_index": [0, 1]}),
            directory / ("clip." + camera + ".timestamps.parquet"),
        )
        if sensor == "timestamp":
            times = reader.frame_times(camera, [130_000])
            expect(list(times) == [100_000], f"selected camera times {times}")
        else:
            image = reader.frames(camera, [130_000])[0]
            expect(
                float(image.mean()) < 20,
                "served later white frame instead of earlier black frame",
            )


@pytest.mark.parametrize("metric", ["ep", "ttc"])
# Audit regression M17
def test_trajectory_metrics_include_endpoints(evaluation, metric):
    from scenario import AgentBox, EgoState, Scenario
    import evaluator
    import metrics

    speed, obstacle = (1, 100) if metric == "ep" else (10, 49)
    t0 = 2_000_000
    ego = [
        EgoState(t, speed * (t - t0) / 1e6, 0, 0, speed, 0)
        for t in range(0, 6_500_000, 500_000)
    ]
    agents = {
        "car": [AgentBox(e.t_us, "car", obstacle, 0, 0, 1, 1, "car") for e in ego]
    }
    scene = Scenario("clip", "synthetic", ego, agents, ego_length=1, ego_width=1)
    obs = evaluator._observation(scene, t0)
    if metric == "ep":
        # The vehicle waits 0.5 s, then covers 3.5 m while the human covers 4 m.
        trajectory, expected = [(0.5 * k, 0.0) for k in range(8)], 3.5 / 4
    else:
        # Last ego centre x=40, contact x=48, speed 10 m/s: within one second.
        trajectory, expected = [(5 * (k + 1), 0.0) for k in range(8)], 0.0
    results = metrics.mf_pdms(
        evaluator._to_world(obs, trajectory),
        evaluator.human_future(scene, t0, 8, 0.5),
        evaluator.history_poses(obs),
        agents,
        1,
        1,
    )
    expect(
        results[metric] == pytest.approx(expected),
        f"{metric}={results[metric]}, expected {expected}",
    )


# Audit regression M16
def test_paired_comparison_requires_a_shared_decision(
    tmp_path, evaluation, monkeypatch, capsys
):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import compare_runs
    import evaluator
    from scenario import AgentBox, EgoState, Scenario

    times = range(0, 20_000_001, 50_000)
    ego = [EgoState(t, 0, 0, 0, 0, 0) for t in times]
    track = [
        AgentBox(t, "actor", max(0, (12_500_000 - t) / 1e5), 0, 0, 1, 1, "car")
        for t in times
    ]
    sc = Scenario(
        "clip",
        "synthetic",
        ego,
        {"actor": track},
        ego_length=1,
        ego_width=1,
        sensor_span_fn=lambda: (0, 20_000_000),
    )
    schedule = evaluator.decision_times(sc, require_sensors=True)
    paths, episodes = [], []
    for name, t in (("early", schedule[0]), ("late", schedule[-1])):
        policy = types.SimpleNamespace(
            name=name,
            needs_sensors=True,
            plan=lambda obs, when=t: (
                [(0.0, 0.0)] * obs.n_steps if obs.t0_us == when else None
            ),
        )
        row = evaluator.evaluate_scenario(policy, sc)
        episodes.append({e["episode_id"] for e in row.pop("_decisions")})
        path = tmp_path / (name + ".parquet")
        pq.write_table(pa.Table.from_pylist([row]), path)
        paths.append(str(path))
    assert all(episodes) and episodes[0].isdisjoint(episodes[1])
    monkeypatch.setattr(sys, "argv", ["compare_runs", *paths])
    compare_runs.main()
    report = capsys.readouterr().out
    expect(
        "A better" not in report and "B better" not in report,
        "declared a win on disjoint windows",
    )


# Audit regression M18
def test_serving_replaces_directory_membership(tmp_path, evaluation, monkeypatch):
    pytest.importorskip("pyarrow")
    import materialize

    catalog = tmp_path / "scenes.csv"
    catalog.write_text(
        "scene_id,last_modified,uuid,hf_revision\nclipgt-A,1,uA,r1\nclipgt-B,1,uB,r1\n"
    )
    cache, served = tmp_path / "cache", tmp_path / "served"
    cache.mkdir()
    for name in ("uA", "uB"):
        with zipfile.ZipFile(cache / (name + ".usdz"), "w") as archive:
            archive.writestr("scene.usda", "#usda 1.0")
    monkeypatch.setattr(materialize, "SIM_SCENES", str(catalog))
    monkeypatch.setattr(materialize, "USDZ_CACHE", str(cache))
    for name in ("A", "B"):
        manifest = materialize.mode_nurec([name], str(served), download=False)
        assert [r["clip_id"] for r in manifest["served"]] == [name]
    actual = sorted(p.stem for p in served.rglob("*.usdz"))
    expect(actual == ["uB"], f"recursive simulator input contains {actual}")
