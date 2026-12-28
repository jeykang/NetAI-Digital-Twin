"""Clips in the files of the NVIDIA dataset go the whole way: adapter, suite, open loop, closed loop.

They are clips of synthetic.py, written in NVIDIA's layout (nvidia_files.py). So what they have to give is known."""
import json
import math
import os
import shutil
import sys
import tarfile
import types
import uuid

import pytest

from . import nvidia_files
from .contracts import LAKEHOUSE, expect

pytest.importorskip("grpc")
pytest.importorskip("numpy")
pytest.importorskip("yaml")
pytest.importorskip("pyarrow")

CLIPS = {str(uuid.uuid5(uuid.NAMESPACE_URL, name)): name for name in ("lead-04", "braking-02", "standing-01", "crossing-02", "bend-01")}
FIRST_US = 1_000_000                    # the first pose of a synthetic clip, and 0 in the files


@pytest.fixture
def files(evaluation, tmp_path, monkeypatch):
    """(the adapter that reads the files, the synthetic one, {clip_id: {track in the files: synthetic track}})."""
    import adapters

    original, root = adapters.get_adapter("synthetic"), str(tmp_path / "nvidia")
    tracks = nvidia_files.write(root, {clip: original.load(name) for clip, name in CLIPS.items()})

    class Here(adapters.NvidiaAdapter):
        _CLIP_CACHE = str(tmp_path / "clip_list.json")

        def __init__(self):
            super().__init__(root)

    monkeypatch.setitem(adapters.ADAPTERS, Here.name, Here)
    return Here(), original, tracks


def test_a_clip_is_read_as_it_was_written(files):
    adapter, original, tracks = files
    expect(sorted(adapter.list_clips()) == sorted(CLIPS), f"{adapter.list_clips()}")
    for clip, name in CLIPS.items():
        sc, real = adapter.load(clip), original.load(name)
        expect(sc.ego[-1].t_us > 130_000_000 and sc.agent_span_us()[1] < 21_000_000, f"{sc.span_us()} {sc.agent_span_us()}")
        for e in real.ego:
            found = sc.ego_at(e.t_us - FIRST_US)
            expect(math.dist((found.x, found.y, found.vx, found.vy, found.ax, found.ay), (e.x, e.y, e.vx, e.vy, e.ax, e.ay)) < 1e-3
                   and abs(math.remainder(found.yaw - e.yaw, 2 * math.pi)) < 1e-6, f"{name}: {found} is not {e}")
        expect({tracks[clip][t] for t in sc.agents} == set(real.agents), f"{set(sc.agents)}")
        for track, boxes in sc.agents.items():
            at = {b.t_us: b for b in real.agents[tracks[clip][track]]}
            apart = max(math.dist((b.x, b.y), (at[t].x, at[t].y)) for b in boxes for t in (b.t_us + FIRST_US - nvidia_files.LATER_US,))
            expect(apart < 1e-3 and len(boxes) > 100, f"{name}: a box of {tracks[clip][track]} is {apart} m off")


def test_a_suite_of_them_is_scored_like_the_same_moments_of_the_original(files, tmp_path):
    import evaluator
    import policies
    import run_suite
    import suites

    adapter, original, _ = files
    suite = suites.build(adapter, "files", "open_loop", list(CLIPS))
    expect(len(suite["cases"]) == 15 and not suite["left_out"] and suite["note"] == suites.NO_DRIVES, f"{suite}")
    expect("15 cases have no images" in suites._count(suite) and "one drive" in suites._count(suite), suites._count(suite))
    for policy in ("replay_human", "constant_velocity"):
        done = run_suite.run(suite, policy, runs=str(tmp_path / "runs"))
        expect(done["complete"], f"{done['missing']}")
        for row in done["rows"]:
            real = evaluator.score_decision(policies.BUILTIN[policy](), original.load(CLIPS[row["clip_id"]]), row["t0_us"] + FIRST_US,
                                            horizon_s=4.0, dt_s=0.5)
            expect(abs(row["score"] - real["mf_pdms"]) < 0.02, f"{policy}, {CLIPS[row['clip_id']]} at {row['t0_us']}: {row['score']}, not {real['mf_pdms']}")


def test_the_adapter_of_june_stops_a_run(files, tmp_path, monkeypatch):
    """With its velocities, a suite can be built and scored like any other, and every score is wrong."""
    import adapters
    import run_suite
    import suites

    june = nvidia_files.june(type(files[0]))
    monkeypatch.setitem(adapters.ADAPTERS, june.name, june)
    suite = suites.build(june(), "june", "open_loop", list(CLIPS))
    with pytest.raises(RuntimeError) as end:
        run_suite.run(suite, "constant_velocity", runs=str(tmp_path / "runs"))
    said = str(end.value)
    expect("nvidia_physicalai_av has not passed the input check, so nothing is scored" in said, said)
    expect("if it had been turned by the ego's heading once too often" in said and "if it were given in the world's frame" in said, said)
    expect(not list((tmp_path / "runs").glob("june--*")), "it is scored all the same")


def test_the_cameras_are_those_of_the_calibration_files(files, capsys):
    import cameras
    import numpy as np
    import registry
    from scenario import Camera

    adapter, _, _ = files
    first, second, third = list(CLIPS)[:3]
    expect(adapter.load(first).cameras == {}, "there are no files with a calibration yet")
    usual = registry.camera_set("nvidia")

    def lens(clip, name, row):
        if clip == second and name == "camera_front_wide_120fov":           # only the way back, from pixels to the angle
            far = np.linspace(0.0, 1500.0, 400)
            angle = np.arctan(far / 900.0)
            back = np.linalg.lstsq(np.stack([far ** n for n in range(1, 5)], 1), angle, rcond=None)[0]
            return {**{k: v for k, v in row.items() if "poly" not in k}, **{f"bw_poly_{n}": v for n, v in enumerate([0.0, *back])}}
        if clip == second and name == "camera_rear_tele_30fov":             # it turns back within the image
            return {**row, "fw_poly_0": 5.0, "fw_poly_2": -9e4}
        if clip == third and name == "camera_front_tele_30fov":             # nothing is said about it
            return {k: v for k, v in row.items() if "poly" not in k}
        return None if clip == third and name == "camera_front_wide_120fov" else row

    nvidia_files.write_calibration(adapter.root, CLIPS, usual, lens, lambda clip, name, row: None if (clip, name) == (third, "camera_rear_tele_30fov") else row)
    seen = np.array([[0.2, 0.1, 1.0], [-1.0, 0.3, 1.0], [0.0, -0.2, 1.0]])
    for name, camera in adapter.load(first).cameras.items():
        want = usual[name]
        cut = Camera(**{**vars(want), "distortion": want.distortion[:3]})   # the files have one coefficient less
        expect((camera.name, camera.width, camera.height, camera.model) == (name, 1920, 1080, "ftheta"), f"{camera}")
        expect(camera.position == pytest.approx(want.position) and np.allclose(camera.rotation, want.rotation, atol=1e-6), f"{camera} is not where {want} is")
        expect(np.allclose(cameras.pixels(camera, seen), cameras.pixels(cut, seen), equal_nan=True), f"{camera} does not see what {cut} sees")
    expect(set(adapter.load(first).cameras) == set(usual) == set(adapter.CAMERAS), "all seven")
    other = adapter.load(second).cameras
    expect(set(usual) - set(other) == {"camera_rear_tele_30fov"} and "the polynomial of its lens turns back within the image" in capsys.readouterr().out, f"{list(other)}")
    at = cameras.pixels(other["camera_front_wide_120fov"], np.array([[0.5, 0.0, 1.0]]))[0]
    expect(math.dist(at, (usual["camera_front_wide_120fov"].cx + 450.0, usual["camera_front_wide_120fov"].cy)) < 2.0, f"{at}")
    expect(set(usual) - set(adapter.load(third).cameras) == {"camera_front_wide_120fov", "camera_front_tele_30fov", "camera_rear_tele_30fov"},
           "two have no lens in the files, and one has no place")


def test_a_policy_with_a_camera_of_its_own_drives_by_their_videos(files, tmp_path, monkeypatch):
    """The whole way from videos and calibration to a score: NVIDIA's front camera, seen as nuPlan's."""
    pytest.importorskip("cv2")
    import registry
    import run_suite
    import suites

    adapter, original, _ = files
    wide, sheet = registry.camera_set("nvidia")["camera_front_wide_120fov"], registry.dataset(adapter.name)
    seen, unseen, dark = (next(c for c, name in CLIPS.items() if name == wanted) for wanted in ("bend-01", "lead-04", "standing-01"))
    # A third of the size, to save time
    small = type(wide)(**{**vars(wide), "width": 640, "height": 360, "fx": wide.fx / 3, "fy": wide.fy / 3, "cx": (wide.cx + 0.5) / 3 - 0.5, "cy": (wide.cy + 0.5) / 3 - 0.5})
    nvidia_files.write_calibration(adapter.root, CLIPS, {wide.name: small}, lambda clip, name, row: None if clip == unseen else row)
    for clip in (seen, unseen):
        nvidia_files.write_video(adapter.root, clip, original.load(CLIPS[clip]), small)
    monkeypatch.setattr(registry, "dataset", lambda name: {**sheet, "images": "drawings", "cameras": {
        wide.name: {**sheet["cameras"][wide.name], "width": 640, "height": 360, "hz": 5}}})
    suite = suites.build(adapter, "videos", "open_loop", [seen, unseen, dark])
    done = run_suite.run(suite, "image_follower_nuplan", runs=str(tmp_path / "runs"))
    rows = {clip: [r for r in done["rows"] if r["clip_id"] == clip] for clip in (seen, unseen, dark)}
    expect([r["status"] for r in rows[seen]] == ["scored"] * 3 and {r["covered"] for r in rows[seen]} == {1.0}, f"{rows[seen]}")
    expect(min(r["score"] for r in rows[seen]) > 0.8, f"{[r['score'] for r in rows[seen]]}")
    expect({(r["status"], r["reason"]) for r in rows[unseen] + rows[dark]} == {("dropped", "no_images")}, f"{rows[unseen]} {rows[dark]}")
    expect("without the calibration of that one its images cannot be converted" in rows[unseen][0]["detail"], f"{rows[unseen][0]['detail']}")


@pytest.fixture
def hub(files, tmp_path, monkeypatch):
    """The dataset as it is on Hugging Face, where the videos and the ego motion of a chunk are one archive. `asked` are the
    files that somebody has fetched."""
    import registry

    root, asked = files[0].root, []
    nvidia_files.write_calibration(root, CLIPS, registry.camera_set("nvidia"))
    for clip in CLIPS:
        for name in ("camera_front_wide_120fov", "camera_cross_left_120fov"):
            folder = os.path.join(root, "camera", name, f"{name}.chunk_0001")
            os.makedirs(folder, exist_ok=True)
            open(os.path.join(folder, f"{clip}.{name}.mp4"), "w").close()

    def hf_hub_download(repo, path, repo_type, token):
        asked.append(path)
        here = os.path.join(root, path)
        if not os.path.exists(here) and path.endswith(".zip") and os.path.isdir(here[:-4]):
            return shutil.make_archive(str(tmp_path / "hub" / os.path.basename(path)[:-4]), "zip", here[:-4])
        return open(here).name

    monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(
        hf_hub_download=hf_hub_download, HfApi=lambda: types.SimpleNamespace(whoami=lambda token: {"name": "somebody"})))
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "evaluation/cluster"))
    return types.SimpleNamespace(root=root, asked=asked)


def _staged(hub, tmp_path, monkeypatch, clips):
    import stage_slice
    from adapters import NvidiaAdapter

    (tmp_path / "clips.txt").write_text("\n".join(clips))
    monkeypatch.setattr(stage_slice.adapters, "get_adapter", lambda name: NvidiaAdapter(hub.root))
    monkeypatch.setattr(sys, "argv", ["stage_slice.py", "--clips-file", str(tmp_path / "clips.txt"), "--out", str(tmp_path / "slice.tar")])
    stage_slice.main()
    with tarfile.open(tmp_path / "slice.tar") as tar:
        tar.extractall(tmp_path / "slice", filter="data")


def _manifest(tmp_path, clips):
    (tmp_path / "slice.json").write_text(json.dumps({"cameras": ["camera_front_wide_120fov", "camera_cross_left_120fov"], "chunks": ["0001"],
                                                     "clips": clips, "clips_by_chunk": {"0001": clips}}))
    return str(tmp_path / "slice.json")


def _fetched_here(hub, tmp_path, monkeypatch, clips, *more):
    import fetch_slice_local

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home/.cache/huggingface").mkdir(parents=True, exist_ok=True)
    (tmp_path / "home/.cache/huggingface/token").write_text("token")
    monkeypatch.setattr(sys, "argv", ["fetch_slice_local.py", "--manifest", _manifest(tmp_path, clips), "--out", str(tmp_path / "slice"), *more])
    fetch_slice_local.main()


def _fetched_by_a_job(hub, tmp_path, monkeypatch, clips):
    job = (LAKEHOUSE / "evaluation/cluster/fetch_slice.sbatch").read_text()
    program = job.split("<<'PY'\n")[1].split("\nPY\n")[0].replace("/scratch/autodr_test/alpamayo_eval", str(tmp_path / "job"))
    (tmp_path / "job/evaluation").mkdir(parents=True)
    (tmp_path / "job/.hf_token").write_text("token")
    monkeypatch.setenv("SLICE_MANIFEST", _manifest(tmp_path, clips))
    monkeypatch.setenv("SLICE_ROOT", str(tmp_path / "slice"))
    exec(program, {})


@pytest.mark.parametrize("make", [_staged, _fetched_here, _fetched_by_a_job])
def test_a_slice_brings_the_calibration_of_its_cameras(files, hub, tmp_path, monkeypatch, make):
    """Without it, a policy that was trained with other cameras gets no images of the slice."""
    from adapters import NvidiaAdapter

    clips = sorted(CLIPS)[:2]
    make(hub, tmp_path, monkeypatch, clips)
    there, whole = NvidiaAdapter(str(tmp_path / "slice")), files[0]
    for clip in clips:
        found = there.load(clip)
        expect(len(found.cameras) == 7 and found.cameras == whole.load(clip).cameras, f"{list(found.cameras)}")
        expect(found.ego == whole.load(clip).ego and found.agents.keys() == whole.load(clip).agents.keys(), "the rest is not the same")
    videos = sorted(f.name for f in (tmp_path / "slice/camera").rglob("*.mp4"))
    expect(len(videos) == 4 and {v.split(".")[0] for v in videos} == set(clips), f"{videos}")


def test_an_older_slice_gets_only_what_it_lacks(files, hub, tmp_path, monkeypatch):
    from adapters import NvidiaAdapter

    clips = sorted(CLIPS)[:2]
    _fetched_here(hub, tmp_path, monkeypatch, clips)
    for what in ("camera_intrinsics", "sensor_extrinsics"):
        shutil.rmtree(tmp_path / "slice/calibration" / what)
    expect(not NvidiaAdapter(str(tmp_path / "slice")).load(clips[0]).cameras, "the slice is not an old one")
    listed = tmp_path / ".av_slice_nurec_clips.txt"
    listed.write_text("those of another slice")
    hub.asked.clear()
    _fetched_here(hub, tmp_path, monkeypatch, clips, "--calibration-only")
    expect(len(NvidiaAdapter(str(tmp_path / "slice")).load(clips[0]).cameras) == 7, "it still has no calibration")
    expect(hub.asked and all(path.startswith("calibration/") for path in hub.asked), f"it also fetched {hub.asked}")
    expect(listed.read_text() == "those of another slice", "it has changed the list of clips")


def test_where_there_are_images_every_case_has_some(files, monkeypatch):
    """There is no calibration in the files, so only the reader tells that there are images."""
    import suites

    adapter, _, _ = files
    monkeypatch.setattr(type(adapter), "sensor_span", lambda self, clip_id: (4_000_000, 17_000_000))
    suite = suites.build(adapter, "seen", "open_loop", list(CLIPS))
    early, late = min(c["t0_us"] for c in suite["cases"]), max(c["t0_us"] for c in suite["cases"])
    expect(early >= 4_000_000 + 3_490_000 and late + 6_400_000 <= 17_000_000, f"from {early} to {late}")
    expect(all(c["episode_id"].endswith(":s") for c in suite["cases"]) and "no images" not in suites._count(suite), suites._count(suite))


def test_they_are_driven_in_closed_loop(files, tmp_path):
    import run_suite
    import suites

    if not os.environ.get("ALPASIM_PYTHON"):
        pytest.skip("ALPASIM_PYTHON does not name a Python with AlpaSim")
    adapter, original, _ = files
    # The labels begin up to 0.7 s into these files
    suite = suites.build(adapter, "driven-files", "closed_loop_tracks", list(CLIPS), takeover_s=4.5)
    same = suites.build(original, "driven", "closed_loop_tracks", list(CLIPS.values()), takeover_s=4.5)
    expect(len(suite["cases"]) == len(same["cases"]) == len(CLIPS), f"{suite['left_out']}")
    results = []
    for one in (suite, same):
        done = run_suite.run(one, "constant_velocity", runs=str(tmp_path / "runs"))
        expect(done["complete"], f"{done['missing']}")
        results.append({CLIPS.get(r["clip_id"], r["clip_id"]): r for r in done["rows"]})
    for name, row in results[0].items():
        real = results[1][name]
        # The files say nothing about road edges, so nobody can tell that it leaves the road, nor that it has not.
        wanted = real["outcome"] if real["outcome"] == "collision" else None
        expect(row["outcome"] == wanted and row["failed"] == (wanted is not None), f"{name}: {row['outcome']}, and {real['outcome']} in the original")
        expect(abs(row["dist_m"] - real["dist_m"]) < 0.5 or real["outcome"] == "off-road", f"{name}: {row['dist_m']} m, not {real['dist_m']}")
    # They have no route either. A policy that needs one follows the path of the recorded driver, and brakes for whoever is on it
    done = run_suite.run(suite, "route_idm", runs=str(tmp_path / "runs"))
    expect(done["complete"] and not any(r["failed"] for r in done["rows"]), f"{done['missing']} {done['rows']}")
    expect(max(r["max_gap_m"] for r in done["rows"]) < 0.5, f"{[(CLIPS[r['clip_id']], r['max_gap_m']) for r in done['rows']]}")
    expect("its route is the path of the recorded driver, since the dataset has none" in done["remarks"], f"{done['remarks']}")
