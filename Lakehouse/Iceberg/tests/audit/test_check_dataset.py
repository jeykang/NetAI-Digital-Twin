"""The input check of a dataset passes what is right, and rejects each of the mistakes that adapters make (recording.py)."""
import math
import os
import re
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
ROAD = ("route", "road edges")


def _answers(out):
    return {f["check"]: f["answer"] for f in out["findings"]}


def _failed(out):
    return [(f["check"], f["text"]) for f in out["findings"] if f["answer"] == "failed"]


def test_a_right_recording_passes_every_question(evaluation, tmp_path):
    import check_dataset

    out = check_dataset.check(recording.Recording(), recording.SHEET, folder=str(tmp_path))
    wanted = dict.fromkeys((*EGO, *OTHERS, "future", "camera camera_front", "calibration of camera_front", "timing of camera_front",
                            "ground", "lidar", *ROAD), "passed")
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


def test_the_synthetic_dataset_passes(evaluation):
    """What it cannot tell is not called right: its roads are level, and hardly anybody walks."""
    import check_dataset
    import registry
    from adapters import get_adapter

    out = check_dataset.check(get_adapter("synthetic"), registry.dataset("synthetic"))
    answers = _answers(out)
    expect({c for c, a in answers.items() if a == "not measured"} == {"slope", "standing", "classes"}, f"{out['findings']}")
    expect({c for c, a in answers.items() if a == "does not apply"} == {"ground", "lidar"}, f"{out['findings']}")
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
    expect(_answers(out) == {**dict.fromkeys(EGO, "passed"), **dict.fromkeys((*OTHERS, "future", "cameras", "ground", "lidar", *ROAD), "does not apply")}
           and out["car"] is None, f"{out['findings']}")
    # A sheet that promises more than the adapter gives, or less
    for adapter, sheet, named in ((Bare(), {**bare, "tracks": True}, {"clips"}), (Bare(), {**bare, "route": True}, {"route"}),
                                  (NoReader(), recording.SHEET, {"sensors"}), (recording.Recording(), {**bare, "road_edges": True}, {"tracks", "route"})):
        failed = _failed(check_dataset.check(adapter, sheet))
        expect({check for check, _ in failed} == named, f"{named}: {failed}")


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
    expect(_answers(out) == {**dict.fromkeys((*EGO, *OTHERS, "future", "ground", "lidar"), "passed"),
                             **dict.fromkeys(("cameras", *ROAD), "does not apply")}, f"{out['findings']}")


@pytest.mark.parametrize("wrong, failing", [
    (("velocity",), {"speed": "it had been turned out of the world's frame"}), (("acceleration",), {"acceleration": "it were given in the world's frame"}),
    (("cloud",), {"ground": "Is the cloud still in the frame of the sensor on the roof?"}),
    (("velocity", "acceleration", "cloud"), {"speed": "", "acceleration": "", "ground": ""})], ids=["velocity", "acceleration", "cloud", "all of them"])
def test_the_adapter_of_june_is_rejected(evaluation, files, tmp_path, monkeypatch, wrong, failing):
    """Its conversions as they were until 57098d6. The dataset records velocity and acceleration in the world frame,
    and clouds in the one of the sensor."""
    import adapters
    import check_dataset
    import dataclasses
    import numpy as np
    import registry

    class June(adapters.NvidiaAdapter):
        def _ego(self, clip_id):
            out = []
            for e in super()._ego(clip_id):
                c, s = math.cos(e.yaw), math.sin(e.yaw)
                if "velocity" in wrong:             # turned as if it were in the vehicle's frame
                    e = dataclasses.replace(e, vx=c * e.vx - s * e.vy, vy=s * e.vx + c * e.vy)
                if "acceleration" in wrong:         # not turned at all
                    e = dataclasses.replace(e, ax=c * e.ax - s * e.ay, ay=s * e.ax + c * e.ay)
                out.append(e)
            return out

    if "cloud" in wrong:                            # decoded, and no more
        monkeypatch.setattr(adapters.NvidiaSensorReader, "_mounting", lambda self, sensor: (np.array([0.0, 0.0, 0.0, 1.0]), np.zeros(3)))
    out = check_dataset.check(_nvidia(files, tmp_path, June), {**registry.dataset("nvidia_physicalai_av"), "cameras": {}})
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
