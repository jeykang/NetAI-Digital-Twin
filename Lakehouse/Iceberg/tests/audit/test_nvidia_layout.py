"""Clips in the files of the NVIDIA dataset go the whole way: adapter, suite, open loop, closed loop.

They are clips of synthetic.py, written in NVIDIA's layout (nvidia_files.py). So what they have to give is known."""
import math
import os
import uuid

import pytest

from . import nvidia_files
from .contracts import expect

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
    adapter, usual = type(adapter)(), registry.camera_set("nvidia")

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

    nvidia_files.write_calibration(adapter.root, CLIPS, usual, lens)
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
    expect(set(usual) - set(adapter.load(third).cameras) == {"camera_front_wide_120fov", "camera_front_tele_30fov"}, "two are missing in the files")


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
    suite = suites.build(adapter, "driven-files", "closed_loop_tracks", list(CLIPS))
    same = suites.build(original, "driven", "closed_loop_tracks", list(CLIPS.values()))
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
