"""The input check of a dataset passes what is right, and rejects each of the mistakes that adapters make (recording.py)."""
import math
import os
import re
import sys
import uuid

import pytest

from . import nvidia_files, recording
from .contracts import expect

pytest.importorskip("numpy")
pytest.importorskip("cv2")
pytest.importorskip("yaml")
pytest.importorskip("pyarrow")

EGO = ("clock", "heading", "attitude", "slope", "speed", "moment", "acceleration", "origin")
OTHERS = ("standing", "moving", "own box", "classes")
ROAD = recording.ROAD
LIDAR = ("clouds", "ground", "lidar")


def _answers(out):
    return {f["check"]: f["answer"] for f in out["findings"]}


def _failed(out):
    return [(f["check"], f["text"]) for f in out["findings"] if f["answer"] == "failed"]


def test_a_right_recording_passes_every_question(evaluation, tmp_path):
    import check_dataset

    out = check_dataset.check(recording.Recording(), recording.SHEET, folder=str(tmp_path))
    wanted = dict.fromkeys((*EGO, *OTHERS, "future", "camera camera_front", "calibration of camera_front", "timing of camera_front",
                            *LIDAR, *ROAD), "passed")
    # Whether the boxes lie on the vehicles in a photograph, a person has to say.
    expect(_answers(out) == {**wanted, "boxes seen by camera_front": "not measured"}, f"{out['findings']}")
    expect(sorted(out["clips"]) == sorted(recording.CLIPS) and out["car"] == "automobile", f"{out['clips']} {out['car']}")
    picture = next(f["text"] for f in out["findings"] if f["check"].startswith("boxes"))
    expect(os.path.getsize(tmp_path / "boxes-camera_front.jpg") > 10_000 and str(tmp_path) in picture, picture)


@pytest.mark.parametrize("name", recording.MISTAKES)
def test_a_mistake_is_rejected_and_named(evaluation, name):
    """And only the question fails that is about it: what follows from the mistake is not measured."""
    import check_dataset

    what, question, words = recording.MISTAKES[name]
    sheet = {**recording.SHEET, "cameras": {k: {**c, **what.get("sheet", {})} for k, c in recording.SHEET["cameras"].items()}}
    # Images take most of the time, so only mistakes that they can show are looked for in them, and in fewer clips.
    seen = question in ("calibration", "timing", "camera", "heading", "attitude", "slope", "future")
    if not seen:
        sheet["cameras"] = {}
    out = check_dataset.check(recording.Mistaken(what), sheet, clips=recording.CLIPS[-4:] if seen else None)
    failed = _failed(out)
    expect(len(failed) == 1 and failed[0][0].split()[0] == question and words in failed[0][1], f"{name}: {failed or 'nothing fails'}")


@pytest.mark.parametrize("name", recording.UNUSUAL)
def test_what_is_only_unusual_is_no_mistake(evaluation, name):
    import check_dataset

    what, questions = recording.UNUSUAL[name]
    out = check_dataset.check(recording.Mistaken(what), {**recording.SHEET, "cameras": {}}, sensors=["lidar"] if "lidar" in questions else [])
    answers = _answers(out)
    expect(not _failed(out) and {answers[q] for q in questions} == {"passed"} and out["car"] == "automobile", f"{name}: {out['findings']} {out['car']}")


def test_the_synthetic_dataset_passes(evaluation):
    """What it cannot tell is not called right: its roads are level, and hardly anybody walks."""
    import check_dataset
    import registry
    from adapters import get_adapter

    out = check_dataset.check(get_adapter("synthetic"), registry.dataset("synthetic"))
    answers = _answers(out)
    expect({c for c, a in answers.items() if a == "not measured"} == {"slope", "standing", "classes"}, f"{out['findings']}")
    expect({c for c, a in answers.items() if a == "does not apply"} == {*LIDAR}, f"{out['findings']}")
    expect(answers["boxes seen by camera_front"] == "passed" and "failed" not in answers.values(), f"{out['findings']}")


def _bgr(images):
    return [image[:, :, ::-1] for image in images]


@pytest.mark.parametrize("change, words", [
    ({"frames": _bgr}, "blue, green, red"), ({"late_us": 500_000}, "0.5 s older"), ({"camera": {"fx": 256.0, "fy": 256.0}}, "a quarter longer"),
    ({"camera": {"position": (1.6, 0.0, 1.15)}}, "0.35 m further up")], ids=["colours", "clock", "focal length", "height"])
def test_drawn_road_users_have_to_be_in_their_boxes(evaluation, monkeypatch, change, words):
    import dataclasses

    import check_dataset
    import registry
    import synthetic

    class Wrong(synthetic.SyntheticAdapter):
        def load(self, clip_id):
            sc = super().load(clip_id)
            return dataclasses.replace(sc, cameras={k: dataclasses.replace(c, **change.get("camera", {})) for k, c in sc.cameras.items()})

        def sensor_reader(self, clip_id, max_t_us):
            reader = super().sensor_reader(clip_id, max_t_us)
            real, late = reader.frames, change.get("late_us", 0)
            reader.frames = lambda camera, t_us: change.get("frames", list)(real(camera, [t - late for t in reader.frame_times(camera, t_us)]))
            return reader

    out = check_dataset.check(Wrong(), registry.dataset("synthetic"))
    failed = _failed(out)
    expect(len(failed) == 1 and failed[0][0] == "boxes seen by camera_front" and words in failed[0][1], f"{failed}")


@pytest.mark.parametrize("model, k", [
    ("pinhole", ()), ("pinhole", (-0.3, 0.1, -0.02)), ("pinhole", (0.2, -0.1, 0.01, 0.15, -0.05, 0.002, 0.001, -0.002)),
    ("pinhole", (0.2, -0.1, 0.01, 0.15, -0.05, 0.002, 0.001, -0.002, 0.003, -0.001, 0.002, 0.001)), ("fisheye", (0.05, -0.01, 0.002, -0.0005)),
    ("fisheye", (0.05, -0.01, 0.002, -0.0005, 1.5))], ids=["plain", "radial", "tangential", "prism", "fisheye", "fisheye with a largest angle"])
def test_a_point_is_seen_where_opencv_sees_it(evaluation, model, k):
    """The coefficients come in the order of protocol.py: k1 to k6, p1, p2, s1 to s4, or k1 to k4."""
    import check_images
    import cv2
    import numpy as np
    from frames import rotation
    from scenario import Camera
    from synthetic import FRONT

    camera = Camera("camera", 1920, 1080, 900.0, 905.0, 955.0, 545.0, (1.5, 0.2, 1.4), FRONT.rotation, model, k)
    seen = np.random.default_rng(1).uniform((-6, -3, 6), (6, 3, 30), (200, 3))              # x right, y down, z ahead
    lens, nowhere = np.array([[900.0, 0.0, 955.0], [0.0, 905.0, 545.0], [0.0, 0.0, 1.0]]), np.zeros(3)
    if model == "fisheye":
        theirs = cv2.fisheye.projectPoints(seen[:, None], nowhere, nowhere, lens, np.array(k[:4]))[0]
    else:
        k = [*k, *[0.0] * 12][:12]
        theirs = cv2.projectPoints(seen, nowhere, nowhere, lens, np.array([*k[:2], *k[6:8], *k[2:6], *k[8:]]))[0]
    ours = check_images.project(seen @ rotation(*FRONT.rotation).T + camera.position, check_images._view(camera))
    expect(np.abs(ours - theirs.reshape(-1, 2)).max() < 1e-6, f"{model} {k}: {ours[:3]} and {theirs[:3]}")


def test_a_place_that_a_lens_cannot_show_is_not_seen(evaluation):
    """Far from the middle the formula of a lens turns back, and would put what is out of sight into the image."""
    import check_images
    import numpy as np
    from scenario import Camera
    from synthetic import FRONT

    camera = Camera("camera", 1920, 1080, 900.0, 900.0, 960.0, 540.0, (0.0, 0.0, 0.0), FRONT.rotation, distortion=(-0.3,))
    points = np.array([[10.0, 3.0, 0.0], [10.0, 19.0, 0.0], [-10.0, 0.0, 0.0]])             # ahead, far to the left, behind
    expect(list(np.isfinite(check_images.project(points, check_images._view(camera))).all(1)) == [True, False, False], "0.3 r^3 is more than r there")


def test_a_lens_that_is_not_known_here_is_not_called_wrong(evaluation):
    import check_dataset

    what = recording._camera(lambda c: {"model": "kannala", "distortion": (0.0, 1.2, 0.1)})
    out = check_dataset.check(recording.Mistaken(what), recording.SHEET, clips=recording.CLIPS[-2:], sensors=["camera_front"])
    found = {f["check"]: f for f in out["findings"]}
    expect(not _failed(out) and found["camera camera_front"]["answer"] == "passed" and "timing of camera_front" not in found, f"{out['findings']}")
    expect(found["calibration of camera_front"]["answer"] == "not measured" and "'kannala'" in found["calibration of camera_front"]["text"], f"{found}")


def test_without_opencv_everything_else_is_looked_at(evaluation, monkeypatch, tmp_path):
    import check_dataset
    import check_inputs

    clips = recording.CLIPS[-2:]
    with monkeypatch.context() as m:
        m.delitem(sys.modules, "check_images", raising=False)
        m.setitem(sys.modules, "cv2", None)                     # as if it were not installed
        out = check_dataset.check(recording.Recording(), recording.SHEET, clips=clips)
        stored = check_inputs.dataset(recording.Recording(), recording.SHEET, runs=str(tmp_path), clips=clips)
    found = {f["check"]: f for f in out["findings"]}
    expect(not _failed(out) and found["sensors"]["answer"] == "not measured" and "cv2" in found["sensors"]["text"], f"{out['findings']}")
    expect(found["speed"]["answer"] == found["future"]["answer"] == "passed", f"{out['findings']}")
    again = check_inputs.dataset(recording.Recording(), recording.SHEET, runs=str(tmp_path), clips=clips)
    expect(again["folder"] == stored["folder"] and "sensors" not in _answers(again) and _answers(again)["camera camera_front"] == "passed",
           f"the package is there now, and the answer is still the old one: {again['findings']}")


def test_a_package_that_a_reader_lacks_is_no_problem_of_the_files(evaluation):
    """NVIDIA's clouds need DracoPy."""
    import check_dataset

    def lacks(reader):
        def lidar(t_us):
            raise ModuleNotFoundError("No module named 'DracoPy'")
        return lidar

    out = check_dataset.check(recording.Mistaken(recording._reader(lidar=lacks)), recording.SHEET, clips=recording.CLIPS[-2:])
    found = {f["check"]: f for f in out["findings"]}
    expect(not _failed(out) and found["sensors"]["answer"] == "not measured" and "DracoPy" in found["sensors"]["text"], f"{out['findings']}")
    expect(found["camera camera_front"]["answer"] == "passed" and "clouds" not in found, f"{out['findings']}")


def test_poses_may_lie_elsewhere_than_at_the_rear_axle(evaluation):
    """If ego_center says so. The recording has them at the axle, 1.4 m behind the middle of the vehicle."""
    import dataclasses

    import check_dataset

    def of(ahead_m, said_m):
        def moved(sc):
            return dataclasses.replace(sc, ego_center=said_m, ego=[
                dataclasses.replace(e, x=e.x + ahead_m * math.cos(e.yaw), y=e.y + ahead_m * math.sin(e.yaw)) for e in sc.ego])
        found = {f["check"]: f for f in check_dataset.check(recording.Mistaken({"load": moved}), recording.SHEET, sensors=[])["findings"]}
        expect(found["heading"]["answer"] == "passed", f"in a turn the vehicle does not go there where it points: {found['heading']}")
        return found["origin"]

    middle = recording.Recording().load("bend-05").ego_center
    for ahead_m in (middle, 2.5):                               # in the middle, and at a sensor further ahead
        found = of(ahead_m, middle - ahead_m)
        expect(found["answer"] == "passed" and f"{ahead_m:.1f} m ahead of the rear" in found["text"], f"{found}")
        found = of(ahead_m, middle)
        expect(found["answer"] == "failed" and f"about {middle - ahead_m:.1f} m" in found["text"].replace("-0.0", "0.0"), f"{found}")


def test_in_a_turn_a_vehicle_need_not_go_where_it_points(evaluation):
    """Its front goes further round than its rear axle."""
    import dataclasses

    import check_dataset

    def circle(sc):
        out, radius, rate, ahead = [], 10.0, 0.5, 2.5
        for e in sc.ego:
            yaw = rate * (e.t_us - sc.ego[0].t_us) / 1e6
            out.append(dataclasses.replace(e, x=radius * math.sin(yaw) + ahead * math.cos(yaw), y=-radius * math.cos(yaw) + ahead * math.sin(yaw), yaw=yaw))
        return dataclasses.replace(sc, ego=out)

    out = check_dataset.check(recording.Mistaken({"load": circle}), recording.SHEET, sensors=[])
    heading = next(f for f in out["findings"] if f["check"] == "heading")
    expect(heading["answer"] == "not measured" and "only 0 half seconds straight on" in heading["text"], f"{heading}")


def test_a_vehicle_that_waits_sees_the_same_image(evaluation):
    import check_dataset

    what = {"load": lambda sc: recording._waits(sc), **recording._reader(
        frames=recording._images(lambda images, r: [recording.photograph(r.sc.clip_id, r.sc.ego[0].t_us)] * len(images)))}
    out = check_dataset.check(recording.Mistaken(what), recording.SHEET, clips=recording.CLIPS[:3], sensors=["camera_front"])
    expect(not _failed(out) and _answers(out)["camera camera_front"] == "passed", f"{out['findings']}")
    expect({_answers(out)[c] for c in ("heading", "speed", "acceleration", "standing")} == {"not measured"}, f"it has not moved: {out['findings']}")


def test_a_heading_of_zero_is_no_quaternion_that_was_left_out(evaluation):
    """In the frame of its first pose, a vehicle that drives straight on has the heading zero all the time."""
    import dataclasses

    import check_dataset

    def eastward(sc):
        x0, y0, speed = sc.ego[0].x, sc.ego[0].y, 9.0
        return dataclasses.replace(sc, agents={}, route=None, road_edges=None, ego=[dataclasses.replace(
            e, x=x0 + speed * (e.t_us - sc.ego[0].t_us) / 1e6, y=y0, z=0.0, yaw=0.0, vx=speed, vy=0.0, ax=0.0, ay=0.0, qx=0.0, qy=0.0, qz=0.0, qw=1.0) for e in sc.ego])

    sheet = {**recording.SHEET, "tracks": False, "route": False, "road_edges": False}
    out = check_dataset.check(recording.Mistaken({"load": eastward}), sheet, sensors=[])
    answers = _answers(out)
    expect(not _failed(out) and [answers[c] for c in ("attitude", "speed", "acceleration")] == ["not measured"] * 3, f"{out['findings']}")


def test_images_without_a_calibration_can_be_looked_at_all_the_same(evaluation):
    import dataclasses

    import check_dataset

    what = {"load": lambda sc: dataclasses.replace(sc, cameras={})}
    out = check_dataset.check(recording.Mistaken(what), recording.SHEET, clips=recording.CLIPS[-2:], sensors=["camera_front"])
    found = {f["check"]: f for f in out["findings"]}
    expect(found["camera camera_front"]["answer"] == "passed" and found["calibration of camera_front"]["answer"] == "not measured"
           and "gives none" in found["calibration of camera_front"]["text"] and not _failed(out), f"{out['findings']}")


def test_at_a_steady_speed_nobody_can_say_how_old_the_images_are(evaluation):
    """Only the calibration shows there."""
    import check_dataset

    for late_us in (0, 500_000):
        out = check_dataset.check(recording.Mistaken({"late_us": late_us}), recording.SHEET, clips=["lead-03"], sensors=["camera_front"])
        found = {f["check"]: f for f in out["findings"]}
        expect(found["calibration of camera_front"]["answer"] == "passed" and found["timing of camera_front"]["answer"] == "not measured"
               and "only 0 pieces of the road in 0 images in which the motion changes" in found["timing of camera_front"]["text"], f"{late_us}: {out['findings']}")


def test_a_camera_may_take_only_two_images_a_second(evaluation):
    """As datasets do that publish only their key frames. Then neighbours are compared, several metres apart."""
    import check_dataset

    def times(reader):
        start = reader.sc.ego[0].t_us
        return lambda camera, t_us, real=reader.frame_times: [start + (t - start) // 500_000 * 500_000 for t in real(camera, t_us)]

    sheet = {**recording.SHEET, "cameras": {"camera_front": {**recording.SHEET["cameras"]["camera_front"], "hz": 2}}}
    for late_us, wanted, words in ((0, "passed", ""), (500_000, "failed", "0.5 s older")):
        out = check_dataset.check(recording.Mistaken({**recording._reader(frame_times=times), "late_us": late_us}), sheet, sensors=["camera_front"])
        found = {f["check"]: f for f in out["findings"]}
        expect(found["camera camera_front"]["answer"] == found["calibration of camera_front"]["answer"] == "passed", f"{out['findings']}")
        expect(found["timing of camera_front"]["answer"] == wanted and words in found["timing of camera_front"]["text"], f"{found['timing of camera_front']}")


def test_images_without_anything_to_see_say_nothing(evaluation):
    """Fog, or a lens that is dirty. That is not the fault of the calibration, and no proof of it either."""
    import check_dataset
    import numpy as np

    def fog(images, reader):
        return [np.random.default_rng(int(image.sum())).integers(118, 122, image.shape, np.uint8) for image in images]

    out = check_dataset.check(recording.Mistaken(recording._reader(frames=recording._images(fog))), recording.SHEET, clips=recording.CLIPS[-4:],
                              sensors=["camera_front"])
    said = [f for f in out["findings"] if "of camera_front" in f["check"]]
    expect(not _failed(out) and [f["answer"] for f in said] == ["not measured"] * 2 and all("only 0 pieces" in f["text"] for f in said), f"{out['findings']}")


def _pairs(clip):
    import check_images
    from drive import Drive

    d = Drive(recording.Recording().load(clip))
    return d, check_images.pairs_of(recording.Recording(), clip, d, "camera_front", recording.CAMERA_HZ)


def test_images_are_compared_where_the_vehicle_moves(evaluation):
    """In this clip it stands for almost half of the time."""
    import numpy as np

    d, pairs = _pairs("standing-03")
    gone = [math.dist(*d.pose(np.array([s1, s2]))[0]) for s1, _, s2, _ in pairs]
    expect(np.mean(np.hypot(*d.v.T) < 2.5) > 0.4 and len(pairs) == 6 and min(gone) > 0.4 and max(gone) < 3.0, f"{gone}")


def test_a_piece_of_the_road_that_is_only_a_few_pixels_high_says_nothing(evaluation):
    """It looks like any other. So where only the far road can be seen, there is nothing to look at."""
    import check_images

    d, pairs = _pairs("lead-03")
    view, taken = check_images._view(d.sc.cameras["camera_front"]), [(s1, a[..., 0], s2, b[..., 0]) for s1, a, s2, b in pairs]
    near = check_images._found_again(taken, d, view)
    expect(min(n for _, n in near) >= 5 and min(found / n for found, n in near) > 0.8, f"{near}")
    for _, before, _, after in taken:
        before[150:], after[150:] = 0, 0                        # the first ten metres in front of the camera
    expect(check_images._found_again(taken, d, view) == [(0, 0)] * len(taken), f"{check_images._found_again(taken, d, view)}")


def test_a_mistake_that_would_change_nothing_is_not_asked_for(evaluation):
    """A camera in the middle that looks straight ahead is its own mirror image."""
    import check_images
    from scenario import Camera
    from synthetic import FRONT

    aside = recording.Recording().load("lead-03").cameras["camera_front"]
    straight = Camera("camera", 480, 270, 240.0, 240.0, 240.0, 135.0, (1.6, 0.0, 1.5), FRONT.rotation)
    left_out = [{*check_images._mistaken(camera)} - {*check_images._rivals(camera)} for camera in (aside, straight)]
    # Its rotation is (0.5, -0.5, 0.5, -0.5), and with w first the same one, only with the opposite sign.
    expect(left_out == [set(), {"y pointed to the right", "its rotation had w first"}], f"{left_out}")


def test_two_calibrations_have_to_differ_to_be_told_apart(evaluation):
    import check_images
    import numpy as np

    def answer(right, wrong, n=10):
        """In twelve images `right` of `n` pieces of the road are found again, and `wrong` of them if the camera looked further up."""
        said = check_images._best("calibration", np.array([(right, n)] * 12, float), {"it looked up": np.array([(wrong, n)] * 12, float)})
        return said["answer"], said["text"]

    for right, wrong, n, wanted, words in ((8, 1, 10, "passed", "80% of 120 pieces"), (1, 8, 10, "failed", "It would be 80% if it looked up"),
                                           (8, 8, 10, "not measured", "80% as well if it looked up"), (1, 0, 10, "not measured", "too little to tell"),
                                           (0, 1, 10, "not measured", "too little to tell"), (3, 0, 3, "not measured", "only 36 pieces")):
        said = answer(right, wrong, n)
        expect(said[0] == wanted and words in said[1], f"{right} and {wrong} of {n}: {said}")


def test_a_box_is_where_its_labels_say_at_the_time_of_the_image(evaluation):
    """An image is often taken between two labels. Of a track that has ended, no box is left."""
    import dataclasses

    import check_images
    from drive import Drive
    from scenario import AgentBox

    sc = recording.Recording().load("lead-03")
    d = Drive(dataclasses.replace(sc, agents={"moves": [
        AgentBox(sc.ego[0].t_us + t_us, "moves", x, 0.0, 0.0, 4.6, 1.9, "automobile") for t_us, x in ((0, 0.0), (100_000, 2.0))]}))
    (label, corners), = check_images._corners(d, 0.05, lambda label: 1.5)
    place = d.frame(0.05).out(corners).mean(0)
    expect(label == "automobile" and abs(place[0] - 1.0) < 1e-6 and abs(place[1]) < 1e-6, f"half way between the two: {place}")
    expect(not check_images._corners(d, 1.0, lambda label: 1.5), "it was seen for the last time 0.9 s before")


def test_the_picture_shows_the_images_with_the_most_boxes(evaluation, tmp_path):
    import dataclasses

    import check_images
    import cv2
    import numpy as np
    import stand_in
    from drive import Drive
    from synthetic import SyntheticAdapter

    adapter = SyntheticAdapter()
    sc = adapter.load("lead-03")
    d, empty = Drive(sc), Drive(dataclasses.replace(sc, agents={}))
    pairs = check_images.pairs_of(adapter, "lead-03", d, "camera_front", 10)[:4]
    path = check_images.picture("camera_front", [(empty, pairs), (d, pairs), (empty, pairs)], str(tmp_path))
    picture = cv2.imread(path)[..., ::-1].astype(int)
    height, width = (size // 2 for size in picture.shape[:2])
    for tile in (picture[y:y + height, x:x + width] for y in (0, height) for x in (0, width)):
        expect(np.abs(tile[:5].mean((0, 1)) - stand_in.SKY).max() < 8, f"the sky has another colour: {tile[:5].mean((0, 1))}")
        lines = (np.abs(tile - (255, 200, 0)) < 60).all(2).sum()
        expect(lines > 40, f"an image without a box, although four have some: {lines}")


def test_sensors_may_run_for_a_part_of_the_clip(evaluation):
    """The motion of the ego is often recorded for longer than the images."""
    import dataclasses

    import check_dataset

    def span(sc):
        return sc.ego[0].t_us + 2_000_000, sc.ego[0].t_us + 8_000_000

    def times(reader):
        begin, end = span(reader.sc)
        return lambda camera, t_us, real=reader.frame_times: [t for t in real(camera, [min(t, end) for t in t_us]) if t >= begin]

    def lidar(reader):
        begin, end = span(reader.sc)
        return lambda t_us, real=reader.lidar: None if t_us < begin else real(min(t_us, end))

    what = {"load": lambda sc: dataclasses.replace(sc, sensor_span_fn=lambda: span(sc)), **recording._reader(frame_times=times, lidar=lidar)}
    out = check_dataset.check(recording.Mistaken(what), recording.SHEET, clips=recording.CLIPS[-4:])
    answers = _answers(out)
    expect(not _failed(out) and [answers[q] for q in ("future", "camera camera_front", "calibration of camera_front", *LIDAR)] == ["passed"] * 6, f"{out['findings']}")


def test_a_heading_goes_on_where_it_jumps(evaluation):
    """Between 3.13 and -3.13 lies the west, not the east."""
    import numpy as np
    from drive import Drive

    d = Drive(recording._to_the_west(recording.Recording().load("lead-03")))
    expect(np.ptp([e.yaw for e in d.sc.ego]) > 6 and np.abs(np.diff(d.yaw)).max() < 0.1, "the ego's")
    expect(max(np.abs(np.diff(yaw)).max() for _, _, yaw, _ in d.tracks.values()) < 0.1, "and those of the others")


def test_no_window_spans_a_gap_in_the_poses(evaluation):
    import numpy as np
    from drive import Drive

    d = Drive(recording._thinned(recording.Recording().load("bend-05")))
    i, j = d.windows(0.5)
    lengths = d.s[j] - d.s[i]
    expect(np.diff(d.s).max() > 1.2 and len(i) > 25 and lengths.min() > 0.37 and lengths.max() < 0.63, f"{np.diff(d.s).max()} {lengths}")


def test_what_a_dataset_does_not_have_is_not_asked_for(evaluation):
    import dataclasses

    import check_dataset

    class Bare(recording.Recording):
        def load(self, clip_id):
            return dataclasses.replace(super().load(clip_id), agents={}, actors_missing="there are no labels", route=None, road_edges=None)

        def sensor_reader(self, clip_id, max_t_us):
            return None

    class NoReader(recording.Recording):
        def sensor_reader(self, clip_id, max_t_us):
            return None

    bare = {**recording.SHEET, "lidar": False, "tracks": False, "route": False, "road_edges": False, "cameras": {}}
    out = check_dataset.check(Bare(), bare)
    expect(_answers(out) == {**dict.fromkeys(EGO, "passed"), **dict.fromkeys((*OTHERS, "future", "cameras", *LIDAR, *ROAD), "does not apply")}
           and out["car"] is None, f"{out['findings']}")

    class Lidar(Bare):
        def sensor_reader(self, clip_id, max_t_us):
            return recording.Recording.sensor_reader(self, clip_id, max_t_us)

    answers = _answers(check_dataset.check(Lidar(), {**bare, "lidar": True}))
    expect([answers[c] for c in LIDAR] == ["passed", "passed", "does not apply"], f"a cloud without tracks: {answers}")
    # A sheet that promises more than the adapter gives, or less
    for adapter, sheet, named in ((Bare(), {**bare, "tracks": True}, {"clips"}), (Bare(), {**bare, "route": True}, {"route"}),
                                  (NoReader(), recording.SHEET, {"sensors"}), (recording.Recording(), {**bare, "road_edges": True}, {"tracks", "route"})):
        failed = _failed(check_dataset.check(adapter, sheet))
        expect({check for check, _ in failed} == named, f"{named}: {failed}")


class Damaged(recording.Recording):
    """`broken`: {clip: what is wrong with its files}."""

    def __init__(self, broken):
        super().__init__()
        self.broken = broken

    def sensor_reader(self, clip_id, max_t_us):
        reader, wrong = super().sensor_reader(clip_id, max_t_us), self.broken.get(clip_id)

        def fails(*_):
            raise RuntimeError("frame 7 cannot be decoded")

        for name, give in {"video": {"frames": fails}, "no video": {"frames": lambda camera, t_us: []}, "cloud": {"lidar": fails},
                           "no camera": {"frame_times": lambda camera, t_us: [], "frames": lambda camera, t_us: []},
                           "camera not named": {"available": lambda: [], "frame_times": fails, "frames": fails},
                           "no cloud": {"lidar": lambda t_us: None}, "flat cloud": {"lidar": lambda t_us, real=reader.lidar: real(t_us)[:, :2]}}.items():
            if name == wrong:
                for what, instead in give.items():
                    setattr(reader, what, instead)
        return reader


@pytest.mark.parametrize("wrong, question, words", [
    ("video", "camera camera_front", "RuntimeError: frame 7 cannot be decoded"), ("no video", "camera camera_front", "gives 0 of 2"),
    ("cloud", "clouds", "RuntimeError: frame 7 cannot be decoded"), ("flat cloud", "clouds", "not of points with x, y and z")])
def test_a_file_that_cannot_be_read_is_a_problem_of_its_clip(evaluation, wrong, question, words):
    """One may happen, several are a failure. None of them ends the check."""
    import check_dataset

    for damaged, answer in ((recording.CLIPS[-1:], "passed"), (recording.CLIPS[-3:], "failed")):
        out = check_dataset.check(Damaged(dict.fromkeys(damaged, wrong)), recording.SHEET, clips=recording.CLIPS[-4:])
        found = next(f for f in out["findings"] if f["check"] == question)
        expect(found["answer"] == answer and words in found["text"] and damaged[0] in found["text"], f"{found}")
        expect([check for check, _ in _failed(out)] == [question] * (answer == "failed"), f"{_failed(out)}")


def test_sensors_that_no_clip_has_are_no_failure_and_no_pass(evaluation):
    """Of a large dataset, only a part of the videos may be on this disk."""
    import check_dataset

    clips = recording.CLIPS[-4:]
    for wrong, question in (("no camera", "camera camera_front"), ("camera not named", "camera camera_front"), ("no cloud", "clouds")):
        out = check_dataset.check(Damaged(dict.fromkeys(clips, wrong)), recording.SHEET, clips=clips)
        found = next(f for f in out["findings"] if f["check"] == question)
        expect(found["answer"] == "not measured" and "none of 4 clips has any" in found["text"] and not _failed(out), f"{out['findings']}")


def test_clips_are_taken_from_all_over(evaluation):
    """Neighbours in a list often come from the same drive."""
    from check_dataset import chosen

    clips = [f"{k:04d}" for k in range(1000)]
    taken = chosen(clips, 12)
    expect(len(taken) == 36 and taken == chosen(clips[::-1], 12) and taken[:15] == chosen(clips, 5), "always the same, and three times as many")
    parts = {int(clip) // 200 for clip in taken[:12]}
    expect(len(parts) > 3, f"all from the same part: {taken[:12]}")


def test_people_have_to_count_as_vulnerable_for_the_adapter_as_well(evaluation):
    """Gold's scorer asks the adapter, and the evaluator asks scenario.VRU_CLASSES."""
    import check_dataset

    class Own(recording.Recording):
        vulnerable = frozenset({"rider"})

    failed = _failed(check_dataset.check(Own(), recording.SHEET, sensors=[]))
    expect([check for check, _ in failed] == ["classes"] and "'person'" in failed[0][1], f"{failed}")


def test_clips_with_images_come_first(evaluation, monkeypatch):
    import dataclasses

    import check_dataset

    seen = ("bend-05", "bend-09")

    class Part(recording.Recording):
        def load(self, clip_id):
            return dataclasses.replace(super().load(clip_id), sensor_span_fn=lambda: (4_000_000, 17_000_000) if clip_id in seen else None)

    monkeypatch.setattr(check_dataset, "_sensors", lambda *what: [])
    for n, sensors, wanted in ((2, None, {*seen}), (2, [], {*check_dataset.chosen(recording.CLIPS, 2)[:2]}), (4, None, None), (7, None, {*recording.CLIPS})):
        clips = check_dataset.check(Part(), recording.SHEET, n=n, sensors=sensors)["clips"]
        expect(len(clips) == n and {*clips} == (wanted or {*clips}) and (sensors == [] or {*seen} <= {*clips}), f"{n} {sensors}: {clips}")


def test_only_the_sensors_that_are_asked_for_are_looked_at(evaluation):
    import check_dataset

    answers = _answers(check_dataset.check(recording.Recording(), recording.SHEET, clips=recording.CLIPS[-2:], sensors=["lidar"]))
    expect(answers["clouds"] == "passed" and answers["cameras"] == "does not apply" and "camera camera_front" not in answers, f"{answers}")
    answers = _answers(check_dataset.check(recording.Recording(), recording.SHEET, clips=recording.CLIPS[-2:], sensors=["camera_front"]))
    expect(answers["camera camera_front"] == "passed" and answers["clouds"] == "does not apply" and "cameras" not in answers, f"{answers}")
    answers = _answers(check_dataset.check(recording.Recording(), recording.SHEET, clips=recording.CLIPS[-2:], sensors=[]))
    expect({answers[c] for c in ("future", "cameras", *LIDAR)} == {"does not apply"} and answers["speed"] == "passed", f"{answers}")


def test_an_adapter_that_finds_nothing_is_told_from_one_that_cannot_read(evaluation, monkeypatch):
    import check_dataset

    monkeypatch.setattr(recording.Recording, "list_clips", lambda self: [])
    failed = _failed(check_dataset.check(recording.Recording(), recording.SHEET))
    expect(failed == [("clips", "the adapter finds none. Is the dataset where it looks?")], f"{failed}")


def test_a_clip_that_cannot_be_loaded_is_passed_over(evaluation):
    import check_dataset

    class Worn(recording.Recording):
        broken = ("bend-05",)

        def load(self, clip_id):
            if clip_id in self.broken:
                raise OSError("a block of the disk is gone")
            return super().load(clip_id)

    out = check_dataset.check(Worn(), recording.SHEET, clips=["bend-05", "bend-09"], sensors=[])
    expect(out["clips"] == ["bend-09"], f"{out['clips']}")
    first = check_dataset.chosen(recording.CLIPS, 2)
    Worn.broken = first[:4]
    out = check_dataset.check(Worn(), recording.SHEET, n=2, sensors=[])
    expect(out["clips"] == first[4:6], f"there are more to take: {out['clips']}")
    Worn.broken = recording.CLIPS
    out = check_dataset.check(Worn(), recording.SHEET, sensors=[])
    expect(_failed(out) == [("clips", "none of 7 clips has ego motion and labels of the others. The last one: OSError: a block of the disk is gone")], f"{out}")


# ── the adapter that was used in June ────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    """The recording in the files of NVIDIA's dataset, with lidar."""
    pytest.importorskip("DracoPy")

    from .contracts import LAKEHOUSE

    with pytest.MonkeyPatch.context() as m:
        m.syspath_prepend(str(LAKEHOUSE / "evaluation"))
        root = tmp_path_factory.mktemp("nvidia")
        clips = {str(uuid.uuid5(uuid.NAMESPACE_URL, name)): recording.Recording().load(name) for name in ("standing-03", "bend-03", "bend-05", "bend-06")}
        nvidia_files.write(str(root), clips)
        nvidia_files.write_lidar(str(root), clips)
        yield str(root)


def _nvidia(root, tmp_path, base=None):
    import adapters

    class Here(base or adapters.NvidiaAdapter):
        _CLIP_CACHE = str(tmp_path / "clip_list.json")

    return Here(root)


def test_the_adapter_of_the_nvidia_dataset_passes(evaluation, files, tmp_path):
    import check_dataset
    import registry

    out = check_dataset.check(_nvidia(files, tmp_path), {**registry.dataset("nvidia_physicalai_av"), "cameras": {}})
    expect(_answers(out) == {**dict.fromkeys((*EGO, *OTHERS, "future", *LIDAR), "passed"),
                             **dict.fromkeys(("cameras", *ROAD), "does not apply")}, f"{out['findings']}")


@pytest.mark.parametrize("wrong, failing", [
    (("velocity",), {"speed": "it had been turned by the ego's heading once too often"}), (("acceleration",), {"acceleration": "it were given in the world's frame"}),
    (("cloud",), {"ground": "Is the cloud still in the frame of the sensor on the roof?"}),
    (("velocity", "acceleration", "cloud"), {"speed": "", "acceleration": "", "ground": ""})], ids=["velocity", "acceleration", "cloud", "all of them"])
def test_the_adapter_of_june_is_rejected(evaluation, files, tmp_path, monkeypatch, wrong, failing):
    import adapters
    import check_dataset
    import numpy as np
    import registry

    if "cloud" in wrong:                            # decoded, and left in the frame of the sensor
        monkeypatch.setattr(adapters.NvidiaSensorReader, "_mounting", lambda self, sensor: (np.array([0.0, 0.0, 0.0, 1.0]), np.zeros(3)))
    june = nvidia_files.june(adapters.NvidiaAdapter, wrong)
    out = check_dataset.check(_nvidia(files, tmp_path, june), {**registry.dataset("nvidia_physicalai_av"), "cameras": {}})
    failed = dict(_failed(out))
    expect(failed.keys() == failing.keys() and all(words in failed[check] for check, words in failing.items()), f"{failed}")


# ── how an answer comes about (findings.py) ──────────────────────────────────────────────


def test_an_answer_needs_evidence_that_could_have_been_another(evaluation):
    import numpy as np
    from findings import PROMISED, settle

    yes, no = np.ones(20, bool), np.zeros(20, bool)

    def answer(right, wrong, **how):
        return settle("speed", "it fits", "cases", {"a": {PROMISED: right, "it were in km/h": wrong}}, **how)

    expect(answer(yes, no)["answer"] == "passed", "it fits, and the mistake does not")
    said = answer(no, yes)
    expect(said["answer"] == "failed" and said["mistake"] == "it were in km/h" and "0% of 20" in said["text"], f"{said}")
    said = answer(yes, yes)
    expect(said["answer"] == "not measured" and "100% as well if it were in km/h" in said["text"], f"{said}")
    said = answer(no, no)
    expect(said["answer"] == "failed" and said["mistake"] is None and "None of the usual mistakes" in said["text"], f"{said}")
    expect(answer(no, no, sure=False)["answer"] == "not measured" and answer(no, yes, sure=False)["answer"] == "failed", "too rough to tell")
    expect(answer(yes[:4], no[:4])["answer"] == "not measured", "four cases are not enough")
    expect(answer(np.r_[yes, no], np.r_[no, no], some=True)["answer"] == "passed", "what neither explains is no case")
    # One bad clip among many is a remark, two of three are not.
    many = {str(k): {PROMISED: yes, "it were in km/h": no} for k in range(12)}
    said = settle("speed", "it fits", "cases", {**many, "bad": {PROMISED: no, "it were in km/h": no}})
    expect(said["answer"] == "passed" and said["text"].endswith("Not in bad"), f"{said}")
    said = settle("speed", "it fits", "cases", {**{k: many[k] for k in "012345678"}, "bad": {PROMISED: no, "it were in km/h": no},
                                                "worse": {PROMISED: no, "it were in km/h": no}})
    expect(said["answer"] == "failed" and "Wrong in 2 of 11 clips, such as bad, worse" in said["text"], f"{said}")


def test_only_the_first_cause_is_reported(evaluation):
    from findings import FAILED, PASSED, finding, in_order

    after = {"moment": ("speed",), "speed": ("moment",), "boxes": ("heading",), "lidar": ("boxes",)}

    def left(*failing):
        """`name`, or `name!` if it can name the mistake"""
        out = in_order([finding(name.rstrip("!"), FAILED, "", "x" if name.endswith("!") else None) for name in failing], after)
        return {f["check"]: re.sub("only once (.*) is right", r"\1", f["text"]) for f in out if f["answer"] != FAILED}

    expect(left("heading", "boxes", "lidar") == {"boxes": "heading", "lidar": "heading"}, f"{left('heading', 'boxes', 'lidar')}")
    expect(left("boxes of the others", "lidar") == {"lidar": "boxes of the others"}, "the first word names a question")
    expect(left("speed", "moment!") == {"speed": "moment"} and left("speed!", "moment") == {"moment": "speed"}, "the one that names a mistake stands")
    expect(left("speed", "moment") == {"moment": "speed"} and left("speed!", "moment!") == {"moment": "speed"}, "or else the first one")
    expect(in_order([finding("boxes", PASSED, "fits"), finding("heading", FAILED, "")], after)[0]["answer"] == PASSED, "what passes, passes")


def test_what_is_waived_hides_nothing(evaluation):
    """It fails for good. Whatever would wait for it would never be reported."""
    from findings import FAILED, finding, in_order

    after = {"speed": ("input",), "boxes": ("heading",)}
    findings = [finding(name, FAILED, "") for name in ("input camera_rear", "input camera_rear 0.3 s back", "speed", "heading", "boxes")]

    def failing(*waived):
        return [f["check"] for f in in_order(findings, after, waived) if f["answer"] == FAILED]

    expect(failing() == ["input camera_rear", "input camera_rear 0.3 s back", "heading"], f"{failing()}")
    expect(failing("input camera_rear") == ["input camera_rear", "input camera_rear 0.3 s back", "speed", "heading"], f"{failing('input camera_rear')}")
    expect(failing("input") == failing("input camera_rear") and failing("inp") == failing("input camera") == failing(), "a waiver is about whole words")
    expect(failing("input camera_rear", "heading")[-2:] == ["heading", "boxes"], f"{failing('input camera_rear', 'heading')}")

    def of_a_dataset(**waived):
        """With headings counted clockwise, the quaternion does not fit them either."""
        import check_dataset

        wrong = recording.Mistaken(recording.MISTAKES["heading counted clockwise"][0])
        return [name for name, _ in _failed(check_dataset.check(wrong, {**recording.SHEET, "cameras": {}, "lidar": False, "waived": waived}))]

    expect(of_a_dataset() == ["heading"] and of_a_dataset(heading="why")[:2] == ["heading", "attitude"], f"{of_a_dataset(heading='why')}")
