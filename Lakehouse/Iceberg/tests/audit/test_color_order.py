"""Which colours the object detector sees.

Ultralytics takes a numpy image to be in OpenCV's channel order (B, G, R) and reverses it
before the network sees it (ultralytics/engine/predictor.py: "BGR to RGB"); only a PIL
image is taken as RGB. An RGB array therefore reaches the network with red and blue
swapped. Each program here gets a red picture, and the detector has to see red.
"""
import importlib
import json
import runpy
import sys
from types import ModuleType, SimpleNamespace

import pytest

from .contracts import LAKEHOUSE, expect

CAMERA = "camera_front_wide_120fov"
LIDAR = "lidar_top_360fov"
RED = (20, 20, 220)              # B, G, R


class _Values:
    """The little of a torch tensor that the programs use."""

    def __init__(self, values):
        self.values = values

    def cpu(self):
        return self

    def numpy(self):
        import numpy as np

        return np.asarray(self.values, dtype=float)

    def __getitem__(self, index):
        return self.numpy()[index]


class _Boxes:
    """One detection."""

    xyxy, conf, cls = _Values([[8, 8, 24, 24]]), _Values([0.9]), _Values([2])

    def __iter__(self):
        return iter([self])


@pytest.fixture
def seen(monkeypatch):
    """Install a stand-in for `ultralytics`; returns the mean (R, G, B) of every picture
    as the network would receive it."""
    pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    pictures = []

    class YOLO:
        def __init__(self, weights):
            pass

        def predict(self, source, **options):
            images = source if isinstance(source, list) else [source]
            for image in images:
                picture = np.asarray(image)
                if isinstance(image, np.ndarray):
                    picture = picture[..., ::-1]
                pictures.append(tuple(int(v) for v in picture.reshape(-1, 3).mean(axis=0)))
            return [SimpleNamespace(boxes=_Boxes(), names={2: "car"}) for _ in images]

    module = ModuleType("ultralytics")
    module.YOLO = YOLO
    monkeypatch.setitem(sys.modules, "ultralytics", module)
    return pictures


def _film(path, frames=100, size=(64, 48)):
    import cv2
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 30, size)
    if not writer.isOpened():
        pytest.skip("MP4 encoder unavailable")
    for _ in range(frames):
        writer.write(np.full((size[1], size[0], 3), RED, np.uint8))
    writer.release()
    return path


def _expect_red(seen, pictures):
    expect(len(seen) == pictures, f"the detector got {len(seen)} pictures, not {pictures}")
    wrong = [p for p in seen if p[0] < p[2] + 50]
    expect(not wrong, f"a red picture reached the network as (R, G, B) {wrong[:3]}")


def _import_fresh(monkeypatch, name):
    """Import a script for this test only: it takes its paths, its arguments and the
    detector from what is there at that moment."""
    monkeypatch.setitem(sys.modules, name, None)     # after the test the entry is as before
    del sys.modules[name]
    return importlib.import_module(name)


def test_the_augmentation_gate(seen, monkeypatch, tmp_path):
    from cosmos_augmentation import safety

    monkeypatch.setattr(safety, "YOLO", sys.modules["ultralytics"].YOLO)
    monkeypatch.setattr(safety, "_model", None)
    film = str(_film(tmp_path / "clip.mp4"))
    safety.hallucination_gate(film, film)
    _expect_red(seen, 2 * len(safety.GATE_IDXS))
    seen.clear()
    safety.find_agent_window(film, samples=2)
    _expect_red(seen, 2 + len(safety.GATE_IDXS))


def test_the_re_detection_check(seen, monkeypatch, tmp_path):
    _film(tmp_path / "abc_day.mp4")
    _film(tmp_path / "abc_fog_aug.mp4")
    report = tmp_path / "gate.json"
    report.write_text(json.dumps([{"clip": "abc", "cond": "fog", "kept": True}]))
    script = str(LAKEHOUSE / "cosmos_augmentation" / "ec_redetection.py")
    monkeypatch.setattr(sys, "argv", [script, str(report), str(tmp_path)])
    runpy.run_path(script)
    _expect_red(seen, 6)


def test_the_camera_only_probe(seen, monkeypatch, tmp_path):
    """The probe decodes to RGB, because the weather transforms work on RGB."""
    import cv2

    pytest.importorskip("PIL")

    class Container:
        def __init__(self, path):
            self.video = cv2.VideoCapture(path)

        def decode(self, video):
            while True:
                ok, bgr = self.video.read()
                if not ok:
                    return
                yield SimpleNamespace(to_ndarray=lambda format, bgr=bgr: {
                    "rgb24": bgr[..., ::-1], "bgr24": bgr}[format])

        def close(self):
            self.video.release()

    av = ModuleType("av")        # PyAV is not installed with the tests
    av.open = Container
    monkeypatch.setitem(sys.modules, "av", av)
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "cosmos_augmentation"))
    monkeypatch.setattr(sys, "argv", ["camera_only_probe.py", "1"])
    _import_fresh(monkeypatch, "transforms")
    probe = _import_fresh(monkeypatch, "camera_only_probe")
    monkeypatch.setattr(probe, "ROOT", str(tmp_path))
    _film(tmp_path / "camera" / CAMERA / "chunk" / f"abc.{CAMERA}.mp4")
    probe.main()
    _expect_red(seen, 1 + len(probe.CONDS))


@pytest.fixture
def downstream(seen, monkeypatch, tmp_path):
    """downstream_utility.py from a folder of its own, so that the outcomes it writes and
    the ones it finds are not the repository's."""
    pytest.importorskip("pyarrow")
    folder = LAKEHOUSE / "planning" / "cosmos3_reason"
    (tmp_path / "downstream_utility.py").write_text((folder / "downstream_utility.py").read_text())
    clip = _film(tmp_path / "abc.mp4")
    # the scorer module loads torch; only its paths are needed
    monkeypatch.setitem(sys.modules, "cosmos3_scorer",
                        SimpleNamespace(ROOT=str(tmp_path), clip_index=lambda: {"abc": str(clip)}))
    monkeypatch.syspath_prepend(str(folder))
    monkeypatch.syspath_prepend(str(tmp_path))
    _import_fresh(monkeypatch, "analyze_axis")
    return _import_fresh(monkeypatch, "downstream_utility")


def test_the_downstream_consumer(seen, downstream):
    expect(downstream.run_consumer(["abc"], "cpu") == {"abc": 0.9}, "no outcome was measured")
    _expect_red(seen, len(downstream.FRACS))


def test_stored_outcomes_with_swapped_colours_are_not_continued(seen, downstream, tmp_path):
    published = tmp_path / ".cohort_outcome.json"
    expect((LAKEHOUSE / "planning" / "cosmos3_reason" / published.name).is_file(),
           "the outcomes behind the published table are gone")
    published.write_text('{"abc": 0.1, "other": 0.2}')
    expect(downstream.run_consumer(["abc"], "cpu") == {"abc": 0.9}, "an outcome from before was used")
    expect(published.read_text() == '{"abc": 0.1, "other": 0.2}', "the published outcomes were changed")
    seen.clear()
    expect(downstream.run_consumer(["abc"], "cpu") == {"abc": 0.9} and not seen,
           "a stored outcome was measured again")


@pytest.fixture
def extract(monkeypatch, tmp_path):
    """demo_wall/extract_assets.py on a small dataset under `tmp_path`: extract(*options)
    returns its manifest."""
    pytest.importorskip("cv2")
    pytest.importorskip("numpy")
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "demo_wall"))
    module = _import_fresh(monkeypatch, "extract_assets")
    monkeypatch.setattr(module, "decode_cloud", lambda *args: 0)
    # it would add difficulties to the manifest of the wall itself
    monkeypatch.setitem(sys.modules, "build_media", SimpleNamespace(annotate_clips=lambda: None))
    out = tmp_path / "clips"

    def run(*options):
        monkeypatch.setattr(sys, "argv", [
            "extract_assets.py", "--nfs", str(tmp_path), "--out", str(out),
            "--scores", str(tmp_path / "no_scores.parquet"), *options])
        module.main()
        return json.loads((out / "manifest.json").read_text())["clips"]

    return run


def _clip_files(root, clip):
    lidar = root / "lidar" / LIDAR / "chunk" / f"{clip}.{LIDAR}.parquet"
    lidar.parent.mkdir(parents=True, exist_ok=True)
    lidar.write_bytes(b"")
    _film(root / "camera" / CAMERA / "chunk" / f"{clip}.{CAMERA}.mp4", frames=20)


def test_the_demo_wall_detections_and_pictures(seen, extract, tmp_path):
    import cv2

    _clip_files(tmp_path, "abc")
    clips = extract("--yolo")
    _expect_red(seen, 1)
    expect([d["label"] for d in clips[0]["detections"]] == ["car"], f"manifest: {clips}")
    b, _, r = cv2.imread(str(tmp_path / "clips" / "abc.jpg")).reshape(-1, 3).mean(axis=0)
    expect(r > b + 100, f"the picture on the wall is not red: B={b:.0f} R={r:.0f}")


def test_the_demo_wall_never_shows_a_withdrawn_clip(extract, tmp_path):
    from nvidia_ingestion.withdrawn import tracked_withdrawn

    withdrawn = next(iter(tracked_withdrawn()))
    for clip in ("kept", withdrawn, "not-in-index"):
        _clip_files(tmp_path, clip)
    (tmp_path / ".withdrawn").mkdir()
    listed = tmp_path / ".withdrawn" / "not_in_index.csv"
    listed.write_text("clip_id,reason\nnot-in-index,x\n")
    expect([c["id"] for c in extract()] == ["kept"], "a withdrawn clip is in the manifest")
    pictures = sorted(p.name for p in (tmp_path / "clips").glob("*.jpg"))
    expect(pictures == ["kept.jpg"], f"pictures were written of {pictures}")
    # a list that cannot be used must not pass for an empty one
    listed.write_text("name\nnot-in-index\n")
    with pytest.raises(ValueError):
        extract()
