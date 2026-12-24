"""What the two planner experiments (planning/diffusiondrive, planning/sparsedrive) are fed."""
import importlib.util
import math
import subprocess
import sys
import types

import pytest

from .contracts import LAKEHOUSE, expect

CLIP = "aaaaaaaa-0000-4000-8000-000000000001"
LIDAR = "lidar_top_360fov"
CAMERAS = ("camera_cross_left_120fov", "camera_front_wide_120fov", "camera_cross_right_120fov")
S = 1_000_000


def _load(monkeypatch, folder, name):
    """Import a script of a planner image. torch and mmcv are not needed for its inputs."""
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")

    class Tensor(np.ndarray):
        def float(self):
            return self.astype(np.float32)

    torch = types.ModuleType("torch")
    torch.float32 = np.float32
    torch.from_numpy = lambda a: a.view(Tensor)
    torch.tensor = lambda v, dtype=None: np.array(v, dtype)
    mmcv, runner = types.ModuleType("mmcv"), types.ModuleType("mmcv.runner")
    mmcv.Config, runner.load_checkpoint = object, None
    for module, stub in (("torch", torch), ("mmcv", mmcv), ("mmcv.runner", runner)):
        monkeypatch.setitem(sys.modules, module, stub)
    monkeypatch.delitem(sys.modules, "test_one_clip", raising=False)
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "planning" / folder))
    spec = importlib.util.spec_from_file_location(name, LAKEHOUSE / "planning" / folder / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def clip(tmp_path):
    """20 s of video at 10 Hz, egomotion to 26.6 s. The car heads north and speeds up steadily:
    1 m/s^2, so its speed in m/s is the time in seconds."""
    np = pytest.importorskip("numpy")
    cv2 = pytest.importorskip("cv2")
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    draco = pytest.importorskip("DracoPy")

    def folder(path):
        (tmp_path / path).mkdir(parents=True, exist_ok=True)
        return tmp_path / path

    for camera in (*CAMERAS, "camera_rear_left_70fov", "camera_rear_right_70fov"):
        base = folder(f"camera/{camera}/{camera}.chunk_0007") / f"{CLIP}.{camera}"
        video = cv2.VideoWriter(f"{base}.mp4", cv2.VideoWriter_fourcc(*"mp4v"), 10, (192, 108))
        for i in range(200):            # gets brighter by one level a frame
            video.write(np.full((108, 192, 3), i, np.uint8))
        video.release()
        pq.write_table(pa.table({"frame_index": list(range(200)),
                                 "timestamp": [i * S // 10 for i in range(200)]}),
                       f"{base}.timestamps.parquet")

    # 2,000 rows to 20 s, 80 more to 26.6 s: the middle row is not at 10 s
    t = [i / 100 for i in range(1000)] + [10 + i / 50 for i in range(830)]
    n, half = len(t), math.sqrt(0.5)
    pq.write_table(pa.table({
        "timestamp": [round(v * S) for v in t], "x": [0.0] * n, "y": [v * v / 2 for v in t],
        "qx": [0.0] * n, "qy": [0.0] * n, "qz": [half] * n, "qw": [half] * n,
        "vx": [0.0] * n, "vy": t, "vz": [0.0] * n, "ax": [0.0] * n, "ay": [1.0] * n,
        "az": [0.1] * n, "curvature": [0.02] * n}),
        folder("labels/egomotion/egomotion.chunk_0007") / f"{CLIP}.egomotion.parquet")

    # sweeps of 0.1 s seen from 1.9 m up: a wall of points at 1 m height, i metres ahead in
    # sweep i, and the road
    def sweep(i):
        wall = [[5.0 + i / 10, y / 10, -0.9] for y in range(-10, 11)]
        road = [[x, y, -1.9] for x in range(-20, 21, 4) for y in range(-20, 21, 4)]
        return draco.encode(np.array(wall + road), quantization_bits=20)

    pq.write_table(pa.table({
        "spin_start_timestamp": [i * S // 10 for i in range(200)],
        "spin_end_timestamp": [(i + 1) * S // 10 for i in range(200)],
        "draco_encoded_pointcloud": [sweep(i) for i in range(200)]}),
        folder(f"lidar/{LIDAR}/{LIDAR}.chunk_0007") / f"{CLIP}.{LIDAR}.parquet")
    mount = {"clip_id": CLIP, "sensor_name": LIDAR, "qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0,
             "x": 1.2, "y": 0.0, "z": 1.9}
    pq.write_table(pa.Table.from_pylist([{**mount, "sensor_name": CAMERAS[1], "z": 1.5}, mount]),
                   folder("calibration/sensor_extrinsics") / "sensor_extrinsics.chunk_0007.parquet")
    return tmp_path


def test_diffusiondrive_inputs_are_of_one_moment_and_in_the_vehicle_frame(clip, monkeypatch):
    np = pytest.importorskip("numpy")
    script = _load(monkeypatch, "diffusiondrive", "test_one_clip")
    t0 = script.scene_time(str(clip), CLIP)
    expect(t0 == 10 * S, f"the middle frame was taken at {t0}")
    images = {}
    monkeypatch.setattr(script, "camera_feature", lambda root, clip_id, t_us: images.update(
        {c: script.load_native(script._video(root, clip_id, c), t_us) for c in CAMERAS}))
    got = script.features(str(clip), CLIP)
    expect(all(abs(image.mean() - 100) < 4 for image in images.values()),
           f"frames {[image.mean() for image in images.values()]}, not number 100")
    status = got["status_feature"]
    expect(status[4:] == pytest.approx([10.0, 0.0, 1.0, 0.0], abs=0.03),
           f"10 m/s forward at 10 s, speeding up with 1 m/s^2: {status[4:]}")

    # the sweep that ended at 10 s is number 99: the wall is 14.9 m ahead of the lidar
    points = script.lidar_points(str(clip), CLIP, t0)
    wall = points[points[:, 2] > 0.5]
    expect(len(wall) == 21 and np.allclose(wall[:, 0], 5.0 + 9.9 + 1.2, atol=0.02)
           and np.allclose(wall[:, 2], 1.0, atol=0.02), f"{wall[:3]}")
    raster = got["lidar_feature"][0]
    rows = {int(r) for r in np.nonzero(raster)[0]}
    expect(rows == {int((16.1 + 32) * 4)}, f"rows with points: {rows}: the wall and nothing of the road")


def test_the_plan_is_compared_with_the_drive_from_the_same_moment(clip, monkeypatch):
    np = pytest.importorskip("numpy")
    script = _load(monkeypatch, "diffusiondrive", "validate")
    monkeypatch.setattr(script, "ROOT", str(clip))
    for idx, speed in ((0.5, 10.0), (0.3, 6.0)):
        t = np.arange(1, 9) * 0.5
        plan = np.stack([speed * t + t * t / 2, np.zeros(8), np.zeros(8)], axis=1)
        error = script.gt_l2(CLIP, plan, idx)
        expect(error < 0.3, f"the human's own drive is {error:.1f} m off itself")


def test_sparsedrive_status_is_of_the_moment_of_the_images(clip, monkeypatch):
    script = _load(monkeypatch, "sparsedrive", "test_one_clip")
    front = clip / f"camera/{CAMERAS[1]}/{CAMERAS[1]}.chunk_0007/{CLIP}.{CAMERAS[1]}.mp4"
    ego = clip / f"labels/egomotion/egomotion.chunk_0007/{CLIP}.egomotion.parquet"
    status, command, seconds = script.build_ego_status(str(ego), script.frame_time(str(front)))
    expect(seconds == pytest.approx(10.0, abs=0.02), f"taken at {seconds} s")
    expect(status == pytest.approx([1, 0, 0.1, 0, 0, 0.2, 10, 0, 0, 0], abs=0.03), f"{status}")
    expect(list(command) == [0, 0, 1], f"going straight north is not a turn: {command}")


@pytest.mark.parametrize("side, command", [(-3.0, [1, 0, 0]), (3.0, [0, 1, 0]), (1.0, [0, 0, 1])])
def test_sparsedrive_is_told_the_side_of_the_turn(tmp_path, monkeypatch, side, command):
    """[right, left, straight on], from where the car is 3 s later."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    script = _load(monkeypatch, "sparsedrive", "test_one_clip")
    n, half = 60, math.sqrt(0.5)                # heads north, so left is -x
    pq.write_table(pa.table({
        "timestamp": [i * S // 10 for i in range(n)], "x": [-side * i / 30 for i in range(n)],
        "y": [1.0 * i for i in range(n)], "qx": [0.0] * n, "qy": [0.0] * n, "qz": [half] * n, "qw": [half] * n,
        **{name: [0.0] * n for name in ("vx", "vy", "vz", "ax", "ay", "az", "curvature")}}),
        tmp_path / "ego.parquet")
    got = list(script.build_ego_status(str(tmp_path / "ego.parquet"), 0)[1])
    expect(got == command, f"{side} m to the left after 3 s: {got}")


def _runner(monkeypatch, root, *extra, stub=True):
    runner = _load(monkeypatch, "diffusiondrive", "runner")
    scored = []

    def score(agent, cap, nfs_root, clip_id, scale):
        scored.append(clip_id)
        return 0.5, 10.0, 0.9, 30.0

    monkeypatch.setattr(runner, "build_agent", lambda: (None, {}))
    if stub:
        monkeypatch.setattr(runner, "score_clip", score)
    monkeypatch.setattr(sys, "argv", ["runner", "--output-dir", str(root / "out"),
                                      "--nfs-root", str(root), *extra])
    runner.main()
    return scored


def test_diffusiondrive_runner_reads_the_given_root_and_skips_withdrawn_clips(tmp_path, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from nvidia_ingestion.withdrawn import tracked_withdrawn

    withdrawn, orphan = sorted(tracked_withdrawn())[0], "0000aaaa-0000-4000-8000-000000000002"
    lidar = tmp_path / f"lidar/{LIDAR}/{LIDAR}.chunk_0007"
    lidar.mkdir(parents=True)
    for name in (CLIP, withdrawn, orphan):
        (lidar / f"{name}.{LIDAR}.parquet").touch()
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn/not_in_index.csv").write_text(f"clip_id\n{orphan}\n")
    # what the run of June left: no version, another score, and a clip that is withdrawn now
    out = tmp_path / "out/planning_shard_00_of_01.parquet"
    out.parent.mkdir()
    old = {"planning_score": 0.1, "mode_spread": 6.0, "mode_entropy": 0.8, "plan_endpoint_m": 9.0,
           "scored_at": "2026-06-22T00:00:00"}
    other = "bbbbbbbb-0000-4000-8000-000000000003"      # its lidar file is not on this disk
    pq.write_table(pa.Table.from_pylist([{"clip_id": c, **old} for c in (withdrawn, CLIP, other)]), out)

    expect(_runner(monkeypatch, tmp_path) == [CLIP], "scored other clips than the one that is current")
    rows = {r["clip_id"]: r for r in pq.read_table(out).to_pylist()}
    expect(set(rows) == {CLIP, other}, f"{set(rows)}")
    expect((rows[CLIP]["planning_score"], rows[CLIP]["inputs_version"]) == (0.5, 2)
           and (rows[other]["planning_score"], rows[other]["inputs_version"]) == (0.1, 1), f"{rows}")
    expect(_runner(monkeypatch, tmp_path) == [], "scored a clip again that is up to date")


def test_diffusiondrive_runner_reports_missing_files_and_keeps_its_result(tmp_path, monkeypatch, capsys):
    pytest.importorskip("cv2")
    pq = pytest.importorskip("pyarrow.parquet")
    lidar = tmp_path / f"lidar/{LIDAR}/{LIDAR}.chunk_0007"
    lidar.mkdir(parents=True)
    (lidar / f"{CLIP}.{LIDAR}.parquet").touch()
    _runner(monkeypatch, tmp_path)
    out = tmp_path / "out/planning_shard_00_of_01.parquet"
    expect(pq.read_table(out).num_rows == 1, "nothing was scored")

    # a clip without its videos has no score, and the run says so
    capsys.readouterr()
    (lidar / f"{CLIP[:-1]}2.{LIDAR}.parquet").touch()
    _runner(monkeypatch, tmp_path, stub=False)
    said = capsys.readouterr().out
    expect(f"1 clip(s) not scored: missing {CAMERAS[1]} (1)" in said, said)
    expect(pq.read_table(out).num_rows == 1, "the score of the other clip is gone")

    # the disk fills up while the result is written
    def full(table, where, *args, **kwargs):
        with open(where, "wb") as half:
            half.write(b"PAR1")
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(pq, "write_table", full)
        with pytest.raises(OSError):
            _runner(patch, tmp_path)
    expect(pq.read_table(out).num_rows == 1, "the stored scores are gone")


def test_diffusiondrive_runner_stops_without_the_list_of_withdrawn_clips(tmp_path):
    """The copy inside the image has no nvidia_ingestion next to it."""
    folder = LAKEHOUSE / "planning/diffusiondrive"
    pytest.importorskip("numpy"), pytest.importorskip("cv2"), pytest.importorskip("pyarrow")
    for name in ("runner.py", "test_one_clip.py"):
        (tmp_path / name).write_text((folder / name).read_text())
    (tmp_path / "torch.py").write_text("")
    run = subprocess.run([sys.executable, str(tmp_path / "runner.py"), "--output-dir", str(tmp_path)],
                         cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    expect(run.returncode != 0 and "run_full.sh" in run.stderr, run.stderr[-500:])
