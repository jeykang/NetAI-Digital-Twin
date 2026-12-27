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


def _braking_scene(heading, speed=3.5):
    """An ego driving straight at `heading` for 2 s before the decision at t0."""
    import math
    from scenario import AgentBox, EgoState, Scenario

    t0 = 2_000_000
    ego = [
        EgoState(t, speed * (t - t0) / 1e6 * math.cos(heading),
                 speed * (t - t0) / 1e6 * math.sin(heading), heading, speed, 0)
        for t in range(0, 6_500_000, 100_000)
    ]
    agents = {"far": [AgentBox(e.t_us, "far", 500, 500, 0, 1, 1, "car") for e in ego]}
    return Scenario("clip", "synthetic", ego, agents, ego_length=4, ego_width=2), t0


# Review finding: a standstill was read as a sudden turn towards heading 0
def test_comfort_does_not_depend_on_the_compass_direction(evaluation):
    import math
    import random

    import evaluator
    import metrics

    # 3.5 m/s to a stop in 0.5 s steps, then standing still: a plain, comfortable stop
    plan = [(1.75, 0.0), (3.0, 0.0), (3.75, 0.0), (4.0, 0.0)] + [(4.0, 0.0)] * 4
    scores = {}
    for name, heading in (("east", 0.0), ("north", math.pi / 2), ("west", math.pi),
                          ("south", -math.pi / 2), ("oblique", 2.2)):
        scene, t0 = _braking_scene(heading)
        obs = evaluator._observation(scene, t0)
        poses = evaluator._to_world(obs, plan)
        kin = metrics._kinematics(poses)
        expect(kin["yaw_rate"] < 1e-6, f"{name}: a straight stop has yaw rate {kin['yaw_rate']:.2f}")
        expect(all(abs(p.yaw - poses[0].yaw) < 1e-9 for p in poses),
               f"{name}: the stopped waypoints face {[round(p.yaw, 2) for p in poses]}")
        scores[name] = (metrics.extended_comfort(poses),
                        metrics.history_comfort(poses, evaluator.history_poses(obs)))
    expect(len(set(scores.values())) == 1 and scores["east"] == (1.0, 1.0),
           f"comfort by direction of travel: {scores}")

    # a parked ego whose recorded position jitters by 2 mm is not spinning
    rng = random.Random(0)
    parked = [metrics.Pose(100_000 * i, 50 + rng.uniform(-0.002, 0.002),
                           -20 + rng.uniform(-0.002, 0.002), 1.0) for i in range(21)]
    expect(metrics._kinematics(parked)["yaw_rate"] < 1e-6,
           f"parked ego yaw rate {metrics._kinematics(parked)['yaw_rate']:.1f} rad/s")

    # real turns are still measured: 10 m/s on a 20 m radius, and a 0.3 m/s creep on a 2 m one
    for speed, radius, dt in ((10.0, 20.0, 0.5), (0.3, 2.0, 0.1)):
        arc = [metrics.Pose(int(k * dt * 1e6), radius * math.sin(speed * k * dt / radius),
                            radius * (1 - math.cos(speed * k * dt / radius)), 0.0)
               for k in range(21)]
        measured = metrics._kinematics(arc)["yaw_rate"]
        expect(abs(measured - speed / radius) < 0.2 * speed / radius,
               f"{speed} m/s on a {radius} m radius: yaw rate {measured:.3f}, not {speed / radius:.3f}")

    # a plan that turns and then stops keeps the heading it arrived with
    scene, t0 = _braking_scene(0.0)
    turned = evaluator._to_world(evaluator._observation(scene, t0),
                                 [(2.0, 0.0), (5.0, 1.0), (7.0, 3.0)] + [(7.0, 3.0)] * 5)
    arrival = turned[2].yaw         # still turning on the last stretch, which leads 45 degrees left
    expect(math.radians(45) < arrival < math.radians(70)
           and all(abs(p.yaw - arrival) < 1e-9 for p in turned[2:]),
           f"headings after the stop: {[round(p.yaw, 2) for p in turned]}")


def _long_scene(clip_id="clip"):
    from scenario import AgentBox, EgoState, Scenario

    times = range(0, 20_000_001, 100_000)
    ego = [EgoState(t, 5.0 * t / 1e6, 0, 0, 5.0, 0) for t in times]
    track = [AgentBox(t, "actor", 5.0 * t / 1e6 + 40, 6, 0, 4, 2, "car") for t in times]
    return Scenario(clip_id, "synthetic", ego, {"actor": track}, ego_length=4, ego_width=2)


# Review finding: one exception in policy.plan ended the whole run
def test_policy_error_skips_the_decision_not_the_run(evaluation, monkeypatch):
    import evaluator

    sc = _long_scene()
    first, second, third = evaluator.decision_times(sc)

    def plan(obs):
        if obs.t0_us == first:
            raise ValueError("camera_front_wide_120fov: request outside recorded coverage")
        if obs.t0_us == second:
            return [(1.0,)] * obs.n_steps          # not a trajectory
        return [(2.5 * (k + 1), 0.0) for k in range(obs.n_steps)]

    policy = types.SimpleNamespace(name="flaky", plan=plan)
    dropped = []
    row = evaluator.evaluate_scenario(policy, sc, dropped)
    expect(row is not None and row["n_decisions"] == 1, f"row: {row}")
    expect([d["t0_us"] for d in row["_decisions"]] == [third], "the good decision was not scored")
    expect([(d["reason"], d["t0_us"]) for d in dropped] == [("plan_failed", first), ("score_failed", second)],
           f"dropped: {dropped}")
    expect("outside recorded coverage" in dropped[0]["detail"], dropped[0]["detail"])

    # across clips: bad clips are skipped, good ones arrive through on_row as they finish
    adapter = types.SimpleNamespace(load=_long_scene)
    seen, dropped = [], []
    policy.plan = lambda obs: (_ for _ in ()).throw(RuntimeError("CUDA out of memory")) \
        if obs.clip_id.startswith("bad") else [(2.5 * (k + 1), 0.0) for k in range(obs.n_steps)]
    rows = evaluator.evaluate(policy, adapter, ["good-1", "bad-1", "good-2"],
                              on_row=lambda r: seen.append(r["clip_id"]), dropped=dropped)
    expect([r["clip_id"] for r in rows] == ["good-1", "good-2"] == seen, f"rows {rows}, seen {seen}")
    expect(len(dropped) == 3 and {d["clip_id"] for d in dropped} == {"bad-1"}, f"{dropped}")

    # a policy that never works stops the run early, with its own error
    monkeypatch.setattr(evaluator, "ABORT_AFTER_FAILURES", 6)
    with pytest.raises(RuntimeError, match="6 decisions failed before any clip was scored.*CUDA"):
        evaluator.evaluate(policy, adapter, [f"bad-{i}" for i in range(50)])


# Review finding: results were written only at the end of the run
def test_interrupted_run_keeps_the_clips_already_scored(tmp_path, evaluation, monkeypatch, capsys):
    pq = pytest.importorskip("pyarrow.parquet")
    import json

    import adapters
    import run_eval

    clips = [f"clip-{i}" for i in range(5)]
    adapter = types.SimpleNamespace(name="synthetic", list_clips=lambda: clips, load=_long_scene)
    monkeypatch.setattr(adapters, "get_adapter", lambda name: adapter)

    def plan(obs):
        if obs.clip_id == "clip-3":
            raise KeyboardInterrupt        # the job is killed while clip-3 is being scored
        if obs.clip_id == "clip-1":
            raise ValueError("no frames")
        return [(2.5 * (k + 1), 0.0) for k in range(obs.n_steps)]

    policy = types.SimpleNamespace(name="probe", plan=plan, is_oracle=False)
    monkeypatch.setattr(run_eval, "load_policy", lambda spec, adapter: policy)
    out, per_decision = tmp_path / "results.parquet", tmp_path / "decisions.parquet"
    argv = ["run_eval", "--out", str(out), "--per-decision", str(per_decision), "--checkpoint-s", "0"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(KeyboardInterrupt):
        run_eval.main()
    expect(not out.exists(), "an interrupted run left a file that looks complete")
    saved = pq.read_table(str(out) + ".partial").to_pylist()
    expect([r["clip_id"] for r in saved] == ["clip-0", "clip-2"], f"partial rows: {saved}")
    expect(not any(k.startswith("_") for k in saved[0]), f"private fields were saved: {list(saved[0])}")
    expect(pq.read_table(str(per_decision) + ".partial").num_rows == 6, "partial decisions missing")
    expect("interrupted" in capsys.readouterr().out, "the run did not say where the rows went")

    # the same run to the end: complete files, no leftovers, the failures on record
    policy.plan = lambda obs: plan(obs) if obs.clip_id != "clip-3" else \
        [(2.5 * (k + 1), 0.0) for k in range(obs.n_steps)]
    monkeypatch.setattr(sys, "argv", argv[:-1] + ["0.0001"])
    run_eval.main()
    rows = pq.read_table(out).to_pylist()
    expect([r["clip_id"] for r in rows] == ["clip-0", "clip-2", "clip-3", "clip-4"], f"rows: {rows}")
    expect(pq.read_table(per_decision).num_rows == 12, "per-decision rows are incomplete")
    expect(sorted(p.name for p in tmp_path.iterdir())
           == ["decisions.parquet", "results.parquet", "results.runmeta.json"],
           f"files left: {sorted(p.name for p in tmp_path.iterdir())}")
    meta = json.loads((tmp_path / "results.runmeta.json").read_text())
    expect(meta["decisions_failed"] == 3 and {d["clip_id"] for d in meta["dropped"]} == {"clip-1"},
           f"run metadata: {meta['decisions_failed']}, {meta['dropped']}")
    expect(meta["clips_scored"] == 4 and meta["decisions_scored"] == 12, "run metadata counts")


# Review finding: every rollout of a clip became its own row of the feature table
def test_feature_table_has_one_row_per_clip(tmp_path, evaluation):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    import skip

    target = "offroad_or_collision_at_fault"
    closed = pd.DataFrame({
        "clip_id": ["A", "A", "A", "B"], "rollout_id": ["2", "0", "1", "0"],
        target: [1.0, 0.0, 1.0, 1.0], "progress": [0.2, 0.9, 0.3, 0.1],
    })
    closed.to_parquet(tmp_path / "per_clip.parquet", index=False)
    open_loop = pd.DataFrame({"clip_id": ["A", "B", "C"], "policy": ["vavam"] * 3,
                              "mf_pdms": [0.9, 0.4, 0.7], "n_decisions": [3, 3, 3]})
    open_loop.to_parquet(tmp_path / "results_vavam.parquet", index=False)
    df = skip.build_features(str(tmp_path / "no-axes"), [str(tmp_path / "results_vavam.parquet")],
                             [("vavam", str(tmp_path / "per_clip.parquet"))], None)
    rows = {r["clip_id"]: r for r in df.to_dict("records")}
    expect(len(df) == 3 and set(rows) == {"A", "B", "C"}, f"clips in the table: {list(df['clip_id'])}")
    # rollout 0 is the label, as in the single-rollout batches and `prospective`'s `single`
    expect(rows["A"][f"cl_vavam_{target}"] == 0.0 and rows["A"]["cl_vavam_progress"] == 0.9,
           f"clip A: {rows['A']}")
    expect(rows["A"]["cl_vavam_n_rollouts"] == 3 and rows["B"]["cl_vavam_n_rollouts"] == 1,
           "the number of rollouts was not kept")
    expect(int(df["has_cl_vavam"].sum()) == 2, "labelled clips miscounted")

    pd.concat([open_loop, open_loop]).to_parquet(tmp_path / "doubled.parquet", index=False)
    with pytest.raises(SystemExit, match="more than one row per clip"):
        skip.build_features(str(tmp_path / "no-axes"), [str(tmp_path / "doubled.parquet")], [], None)
