"""Gold's signals come out of the dataset's adapter. For NVIDIA's dataset they are the ones from before, and a dataset
that has nothing but an adapter gets them too."""
import dataclasses
import math
import random
import sys
import types

import pytest

from . import nvidia_files
from .contracts import expect
from .test_signal_runners import PLANNING, SCORES, _Detector, _rows, _script

pytest.importorskip("pyarrow")

# clip: (conflict_load, 9 x conflict_score, [multidir, closing, vru, cls_div, rare], behavioral_score), as computed by
# the programs at a695e85, which read NVIDIA's archives themselves
BEFORE = {
    "lead-01": (0.043730613092, 4, [0.666666667, 0.666666667, 0.0, 0.0, 0.0], 0.361111111111),
    "lead-03": (0.035462363173, 2, [2.0, 0.666666667, 1.0, 0.693147181, 0.0], 0.650000000000),
    "braking-01": (0.084569422246, 9, [1.333333333, 1.0, 0.0, 0.0, 0.0], 0.594444444444),
    "braking-06": (0.037928419413, 3, [1.333333333, 0.666666667, 0.0, 0.0, 0.0], 0.355555555556),
    "standing-02": (0.058304998272, 8, [0.666666667, 1.333333333, 0.0, 0.23104906, 1.0], 0.694444444444),
    "standing-09": (0.047796300387, 6, [1.666666667, 1.0, 0.0, 0.0, 0.0], 0.522222222222),
    "crossing-03": (0.011117700473, 1, [1.666666667, 0.333333333, 0.0, 0.0, 0.0], 0.283333333333),
    "crossing-06": (0.044789801489, 5, [1.666666667, 0.666666667, 0.666666667, 0.46209812, 0.0], 0.683333333333),
    "bend-01": (0.058011226010, 7, [0.666666667, 0.666666667, 0.333333333, 0.23104906, 1.0], 0.694444444444),
    "bend-02": (0.0, 0, [0.0, 0.0, 0.0, 0.0, 0.0], 0.161111111111)}
CLASSES = {("standing-02", "standing-0"): "other_vehicle", ("lead-03", "behind"): "rider", ("bend-01", "oncoming-1"): "animal"}


@pytest.fixture
def nvidia(tmp_path, evaluation):
    """Ten clips in NVIDIA's layout."""
    from synthetic import SyntheticAdapter

    clips = {}
    for name in BEFORE:
        sc = SyntheticAdapter().load(name)
        clips[name] = dataclasses.replace(sc, agents={
            track: [dataclasses.replace(b, label=CLASSES.get((name, track), b.label)) for b in boxes]
            for track, boxes in sc.agents.items()})
    nvidia_files.write(tmp_path, clips)
    return tmp_path


def test_the_values_are_those_from_before(nvidia):
    for name in SCORES:
        run = _script(name, nvidia)
        expect(run.returncode == 0, f"{name}: {run.stdout}{run.stderr}")
    conflict, behavioral = (_rows(nvidia / SCORES[name]) for name in ("conflict_runner", "behavioral_runner"))
    for clip, (load, rank, axes, score) in BEFORE.items():
        row, other = conflict[clip], behavioral[clip]
        found = [row["conflict_load"], 9 * row["conflict_score"], *(other[a] for a in (
            "multidir", "closing", "vru", "cls_div", "rare")), other["conflict"], other["behavioral_score"]]
        expect(found == pytest.approx([load, rank, *axes, load, score], abs=2e-9), f"{clip}: {found}")


def test_the_general_way_to_the_boxes_gives_the_same_as_nvidias_own(nvidia, monkeypatch):
    """NVIDIA's adapter hands out boxes as they are stored, seen from the vehicle. For any other dataset they are
    computed from the scenario, where they are in the world."""
    from adapters import NvidiaAdapter
    from planning import signals

    monkeypatch.setattr(NvidiaAdapter, "_CLIP_CACHE", str(nvidia / "clips.json"))
    own = NvidiaAdapter(str(nvidia))
    general = types.SimpleNamespace(list_clips=own.list_clips, load=own.load)
    fields = ("t", "track", "x", "y", "cls")
    found, expected = dict(signals.boxes(general, fields)), dict(signals.boxes(own, fields))
    expect(sorted(found) == sorted(expected) == sorted(BEFORE), f"clips: {sorted(found)}")
    for clip, columns in expected.items():
        theirs, ours = (sorted(zip(d["t"], map(str, d["track"]), d["cls"], d["x"], d["y"])) for d in (columns, found[clip]))
        expect(len(theirs) == len(ours) and all(
            a[:3] == b[:3] and math.dist(a[3:], b[3:]) < 1e-6 for a, b in zip(theirs, ours)), f"{clip}: other boxes")
    expect(set(dict(signals.boxes(own, ("x",)))["lead-01"]) == {"x"}, "columns that nobody asked for")


def _highest(rule, d):
    """The moment with the highest load, by looking at every box at every moment."""
    best, tracks = (None, 0.0), {}
    for i, track in enumerate(d["track"]):
        tracks.setdefault(track, []).append(i)
    for t in range(min(d["t"], default=0), max(d["t"], default=-1) + 1, rule.STEP):
        nearest = [min(ids, key=lambda i: (abs(d["t"][i] - t), d["t"][i], i)) for ids in tracks.values()]
        load = sum(rule.share(d["x"][i], d["y"][i]) for i in nearest if abs(d["t"][i] - t) <= rule.WIN)
        if load > best[1] + 1e-9:
            best = t, load
    return best


def test_the_peak_is_the_moment_with_the_highest_load(evaluation):
    from planning import conflict_runner as rule

    rng, tried = random.Random(7), 0
    for n in range(60):
        rows = []
        for track in range(n % 7):
            x, y, pace = rng.uniform(-10, 45), rng.uniform(-9, 9), rng.choice([0.0, -4.0, 6.0])
            first, step = rng.randrange(1_000_000, 4_000_000, 25_000), rng.choice([50_000, 100_000, 150_000, 400_000])
            for k in range(rng.randrange(1, 40)):       # with boxes twice at the same time, and in no order
                rows.append((first + (k - k % 9 // 8) * step, f"track-{track}", x + pace * k * step / 1e6, y))
        rng.shuffle(rows)
        boxes = dict(zip(("t", "track", "x", "y"), map(list, zip(*rows)))) if rows else {k: [] for k in ("t", "track", "x", "y")}
        when, load = rule.busiest(boxes)
        expect((when, pytest.approx(load)) == _highest(rule, boxes), f"{n}: {when}, {load}, not {_highest(rule, boxes)}")
        tried += when is not None
    expect(tried > 40, f"only {tried} cases with anybody ahead")
    still = {"t": [0, 100_000, 200_000], "track": ["car"] * 3, "x": [9.0] * 3, "y": [0.0] * 3}
    expect(rule.busiest(still) == (0, 0.1), f"nobody moves: {rule.busiest(still)}, not the first moment")
    passing = {"t": [n * 100_000 for n in range(11)], "track": ["car"] * 11, "x": [30.0] * 3 + [4.0] + [30.0] * 7, "y": [0.0] * 11}
    expect(rule.busiest(passing) == (300_000, 0.2), f"close for a tenth of a second: {rule.busiest(passing)}")
    gone = {"t": [0, 1_000_000], "track": ["car"] * 2, "x": [9.0] * 2, "y": [0.0] * 2}
    expect(rule.clip_load(gone) == 0.0, "a box counts at a moment that is more than 0.1 s away")


def test_the_box_programs_run_on_a_dataset_that_has_no_files(tmp_path, evaluation):
    from planning import conflict_runner as rule, signals
    from synthetic import SyntheticAdapter

    dataset = SyntheticAdapter()
    for name in SCORES:
        run = _script(name, None, "--dataset", "synthetic", "--root", tmp_path, cwd=tmp_path)
        expect(run.returncode == 0, f"{name}: {run.stdout}{run.stderr}")
        expect(sorted(_rows(tmp_path / SCORES[name])) == sorted(dataset.list_clips()), f"{name}: other clips")
    conflict, behavioral = (_rows(tmp_path / SCORES[name]) for name in ("conflict_runner", "behavioral_runner"))
    expect({c: r["conflict_load"] for c, r in conflict.items()} == pytest.approx({c: r["conflict"] for c, r in behavioral.items()}),
           "the two programs do not see the same traffic")
    for clip in dataset.list_clips():
        sc, row, peak = dataset.load(clip), conflict[clip], conflict[clip]["peak_us"]
        d = signals.seen_from_vehicle(sc)
        load = {t: 0.0 for t in d["t"]}                     # all boxes are at one of the same 201 moments
        for t, x, y in zip(d["t"], d["x"], d["y"]):
            load[t] += rule.share(x, y)
        expect(row["peak_load"] == pytest.approx(max(load.values())) and (
            peak is None if not row["peak_load"] else load[peak] == pytest.approx(row["peak_load"])), f"{clip}: {row}")
        on_foot = any(boxes[0].label == "person" for boxes in sc.agents.values())
        expect((behavioral[clip]["vru"] > 0) == on_foot, f"{clip}: {behavioral[clip]}")
    expect(behavioral["bend-02"]["behavioral_score"] == min(r["behavioral_score"] for r in behavioral.values()),
           "an empty road is not the easiest clip")
    run = _script("conflict_runner", None, "--dataset", "synthetic", cwd=tmp_path)
    expect(run.returncode != 0 and "--root" in run.stderr, f"without a folder for its signals: {run.stderr}")


@pytest.fixture
def dataset(tmp_path, evaluation, monkeypatch):
    """A dataset with four clips, of which `dataset.trouble` says what is wrong with them. `dataset.run` starts a
    program of planning/ on it in this process and returns what it says when it stops."""
    import importlib

    import adapters
    from synthetic import SyntheticAdapter

    state = types.SimpleNamespace(trouble={}, withdrawn=frozenset(), root=tmp_path)

    class Adapter(SyntheticAdapter):
        name = "small"

        def list_clips(self):
            return ["bend-02", "crossing-06", "lead-01", "standing-02"]

        def blocked(self):
            return state.withdrawn

        def load(self, clip_id):
            wrong = state.trouble.get(clip_id)
            if isinstance(wrong, Exception):
                raise wrong
            return None if wrong == "no data" else dataclasses.replace(
                super().load(clip_id), actors_missing=wrong, **({"agents": {}} if wrong else {}))

    def run(program, *more):
        try:
            importlib.import_module(program).main(["--dataset", "small", "--root", str(tmp_path), *more])
        except SystemExit as stopped:
            return str(stopped.code)

    monkeypatch.setitem(adapters.ADAPTERS, "small", Adapter)
    state.adapter, state.run = Adapter, run
    return state


@pytest.mark.parametrize("name", SCORES)
def test_a_clip_that_the_adapter_cannot_load_is_named_and_keeps_its_row(dataset, name, capsys):
    file, load = dataset.root / SCORES[name], {"conflict_runner": "conflict_load", "behavioral_runner": "conflict"}[name]
    expect(dataset.run(f"planning.{name}") is None, "the first run")
    before = _rows(file)
    dataset.trouble = {"crossing-06": OSError("a disk is gone"), "lead-01": "labels cannot be read", "standing-02": "no data"}
    said = dataset.run(f"planning.{name}")
    expect(all(clip in said for clip in dataset.trouble) and "bend-02" not in said, f"named: {said}")
    out = capsys.readouterr().out
    expect(all(reason in out for reason in ("a disk is gone", "labels cannot be read", "no ego motion")), out)
    was, now = ({c: (r[load], r["scored_at"], r.get("peak_us")) for c, r in rows.items() if c in dataset.trouble}
                for rows in (before, _rows(file)))
    expect(now == was and (name != "conflict_runner" or was["lead-01"][2]), f"a row has changed: {now}, not {was}")
    del dataset.trouble["lead-01"]
    dataset.withdrawn = frozenset({"lead-01"})          # it can be read, but must not be
    dataset.run(f"planning.{name}")
    expect(sorted(_rows(file)) == ["bend-02", "crossing-06", "standing-02"], f"left: {sorted(_rows(file))}")
    dataset.trouble["bend-02"], stored = "labels cannot be read", file.read_bytes()
    expect("was not written" in dataset.run(f"planning.{name}") and file.read_bytes() == stored, "nothing could be read")


def test_the_camera_programs_take_their_images_from_the_adapter(dataset, monkeypatch, capsys):
    """The images of any dataset are RGB (scenario.SensorReader), and the detector wants BGR."""
    pytest.importorskip("cv2")
    import synthetic
    from nvidia_ingestion import sky_brightness_runner as sky

    asked, draw = [], synthetic.SyntheticSensorReader.frames
    monkeypatch.setattr(synthetic.SyntheticSensorReader, "frames", lambda self, camera, times: (
        asked.append((camera, [round((t - synthetic.START_US) / 1e6, 3) for t in times])), draw(self, camera, times))[1])
    dataset.trouble = {"lead-01": OSError("a disk is gone")}
    sky.run(str(dataset.root), dataset="small")
    values = {clip: row["sky_value"] for clip, row in _rows(dataset.root / ".sky/sky_brightness.parquet").items()}
    expect(values == {"bend-02": 235.0, "crossing-06": 235.0, "standing-02": 235.0, "lead-01": None}, f"{values}")
    expect(asked == [("camera_front", [0.0, 10.0, 20.0])] * 3, f"asked for {asked}")

    asked.clear()
    detector = _Detector(lambda frame: 0.75)
    monkeypatch.setitem(sys.modules, "ultralytics", types.SimpleNamespace(YOLO=lambda _weights: detector))
    monkeypatch.setattr(sys, "path", [*sys.path, str(PLANNING)])
    sys.modules.pop("camera_perception_runner", None)
    said = dataset.run("camera_perception_runner")
    expect("1 of 4 clips" in said and "lead-01" in said, f"{said}")
    expect(asked == [("camera_front", [6.0, 10.0, 14.0])] * 3, f"asked for {asked}")
    expect([tuple(map(int, frame[0, 0])) for frame in detector.frames] == [(235, 220, 205)] * 9,
           f"the sky reaches the detector as (blue, green, red) = {detector.frames[0][0, 0]}")
    expect(all(frame.flags["C_CONTIGUOUS"] for frame in detector.frames), "a frame is a view with negative strides")

    # nobody is ever near the vehicle in bend-02: its low confidence says that the road is empty
    dataset.trouble = {}
    dataset.run("planning.behavioral_runner")
    run = _script("write_camera_gated", dataset.root)
    gated = {c: r["low_conf"] for c, r in _rows(dataset.root / ".camera_perception/camera_gated.parquet").items()}
    expect(run.returncode == 0 and gated == {"bend-02": 0.0, "crossing-06": 0.25, "standing-02": 0.25}, f"{gated} {run.stderr}")

    monkeypatch.setattr(dataset.adapter, "front_camera", None)
    with pytest.raises(SystemExit, match="no camera that looks ahead"):
        sky.run(str(dataset.root), dataset="small")


def test_the_front_camera_is_the_widest_one_that_looks_ahead(evaluation):
    """The adapter names it, so that the programs need no sheet. The two have to agree."""
    import registry
    from adapters import ADAPTERS

    for name in registry.names("datasets"):
        ahead = {camera: c["view_deg"] for camera, c in registry.dataset(name)["cameras"].items() if c["looks"] == "front"}
        front = getattr(ADAPTERS[name], "front_camera", None)
        expect(front == max(ahead, key=ahead.get, default=None), f"{name}: {front} of {ahead}")
