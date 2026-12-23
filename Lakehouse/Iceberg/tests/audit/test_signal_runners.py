"""The programs that write the difficulty signals: sky brightness, conflict, behavioral
and camera perception, with the two scripts between the camera scores and Gold, and the
planning diagnostic.

They run by hand, often again over files of an earlier run. What the tests hold them to:
a run that measures only part of the clips (a limit, Ctrl-C, a broken archive, a missing
package) leaves the stored rows of the others alone and says so with its exit code.

Host programs: the tests need pyarrow and are skipped without it. One needs Spark too.
"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import types
import uuid
import zipfile

import pytest

from .contracts import LAKEHOUSE, expect

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

CAMERA = "camera_front_wide_120fov"
PLANNING = LAKEHOUSE / "planning"
CLIPS = [str(uuid.UUID(int=i + 1)) for i in range(6)]


def _rows(path):
    return {r["clip_id"]: r for r in pq.read_table(path).to_pylist()}


def _video_files(root, clips):
    """Empty files with the names of front-wide videos."""
    chunk = root / "camera" / CAMERA / f"{CAMERA}.chunk_0001"
    chunk.mkdir(parents=True, exist_ok=True)
    for clip in clips:
        (chunk / f"{clip}.{CAMERA}.mp4").write_bytes(b"")


# ------------------------------------------------------------------- sky brightness

@pytest.fixture
def sky(tmp_path, monkeypatch):
    """The sky runner over six videos whose values the test sets: `sky.value` maps a
    clip to its brightness (None: the video cannot be decoded)."""
    from nvidia_ingestion import sky_brightness_runner as runner

    monkeypatch.setitem(sys.modules, "cv2", types.ModuleType("cv2"))
    _video_files(tmp_path, CLIPS)
    value = dict.fromkeys(CLIPS, 100.0)

    def measure(clip, _path, _n_frames=3):
        if value[clip] is KeyboardInterrupt:
            raise KeyboardInterrupt
        known = value[clip] is not None
        return {"clip_id": clip, "sky_value": value[clip], "sky_min": value[clip],
                "sky_max": value[clip], "n_frames": 3 if known else 0, "measured_at": "now"}

    monkeypatch.setattr(runner, "measure_clip", measure)

    def run(**options):
        runner.run(str(tmp_path), workers=1, **options)

    def stored():
        return {c: r["sky_value"] for c, r in _rows(runner.out_path(str(tmp_path))).items()}

    run()
    expect(stored() == value, "the first run did not store every clip")
    return types.SimpleNamespace(run=run, stored=stored, value=value,
                                 folder=tmp_path / runner.OUT_DIR)


def test_forced_sky_run_with_a_limit_keeps_the_other_clips(sky):
    sky.value.update(dict.fromkeys(CLIPS, 50.0))
    sky.run(force=True, limit=2)
    expect(sky.stored() == {**dict.fromkeys(CLIPS, 100.0), **dict.fromkeys(CLIPS[:2], 50.0)},
           f"after --force --limit 2 the file holds {sky.stored()}")


def test_interrupted_forced_sky_run_keeps_the_other_clips(sky):
    sky.value.update({**dict.fromkeys(CLIPS, 50.0), CLIPS[3]: KeyboardInterrupt})
    with pytest.raises(KeyboardInterrupt):
        sky.run(force=True, checkpoint_every=2)
    expect(sky.stored() == {**dict.fromkeys(CLIPS, 100.0), **dict.fromkeys(CLIPS[:2], 50.0)},
           f"after Ctrl-C the file holds {sky.stored()}")


def test_sky_value_survives_a_video_that_cannot_be_read_again(sky, capsys):
    sky.value.update({**dict.fromkeys(CLIPS, 50.0), CLIPS[1]: None})
    sky.run(force=True)
    expect(sky.stored() == {**dict.fromkeys(CLIPS, 50.0), CLIPS[1]: 100.0},
           f"the file holds {sky.stored()}")
    expect(CLIPS[1] in capsys.readouterr().out, "the clip that keeps its old value is not named")


def test_sky_run_that_reads_no_video_at_all_is_an_error(sky):
    sky.value.update(dict.fromkeys(CLIPS, None))
    with pytest.raises(SystemExit, match="none of the 6 videos could be decoded"):
        sky.run(force=True)
    expect(sky.stored() == dict.fromkeys(CLIPS, 100.0), f"the file holds {sky.stored()}")


def test_sky_runner_stops_without_opencv(sky, monkeypatch):
    # None in sys.modules makes `import cv2` fail, as on a host without the package
    monkeypatch.setitem(sys.modules, "cv2", None)
    sky.value.update(dict.fromkeys(CLIPS, None))      # what every clip then looks like
    with pytest.raises(SystemExit, match="cv2"):
        sky.run(force=True)
    expect(sky.stored() == dict.fromkeys(CLIPS, 100.0), f"the file holds {sky.stored()}")


def test_sky_file_survives_a_full_disk(sky, monkeypatch):
    def write_part(_table, where, **_options):
        with open(where, "wb") as handle:
            handle.write(b"PAR1 and then")
        raise OSError(28, "No space left on device")

    sky.value.update(dict.fromkeys(CLIPS, 50.0))
    with monkeypatch.context() as patch:
        patch.setattr(pq, "write_table", write_part)
        with pytest.raises(OSError, match="No space left"):
            sky.run(force=True)
    expect(sky.stored() == dict.fromkeys(CLIPS, 100.0), f"the file holds {sky.stored()}")
    expect(os.listdir(sky.folder) == ["sky_brightness.parquet"],
           f"a partial file is left: {os.listdir(sky.folder)}")


# ------------------------------------------------------ conflict and behavioral axes

LABELS = "labels/obstacle.offline"
SCORES = {"conflict_runner": ".conflict/conflict_shard_00_of_01.parquet",
          "behavioral_runner": ".behavioral/behavioral_shard_00_of_01.parquet"}


def _label_archive(root, chunk, clips):
    """Zip `chunk` with one label file per clip. `clips` maps a clip to the distance of
    the car ahead of it, or to None for a label file without boxes."""
    folder = root / LABELS
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"obstacle.offline.chunk_{chunk:04d}.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for clip, distance in clips.items():
            times = [] if distance is None else [i * 100_000 for i in range(10)]
            n = len(times)
            table = pa.table({
                "timestamp_us": pa.array(times, pa.int64()), "track_id": pa.array(["car"] * n, pa.string()),
                "center_x": pa.array([distance] * n, pa.float64()), "center_y": pa.array([0.0] * n, pa.float64()),
                "label_class": pa.array(["automobile"] * n, pa.string()),
            })
            buffer = io.BytesIO()
            pq.write_table(table, buffer)
            archive.writestr(f"{clip}.obstacle.offline.parquet", buffer.getvalue())
    return path


# Runs a program like `python program.py`, but ends the process through os._exit. pyarrow
# (27.0.0, for one) now and then aborts a process that ends right after a threaded read,
# when the program has done all its work: the exit code is then -6 instead of its own.
# With FULL_DISK set no file can grow beyond 0 bytes, so every write fails.
RUN = """
import os, runpy, sys, traceback
if os.environ.pop("FULL_DISK", None):
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
del sys.argv[0]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
    status = 0
except SystemExit as stop:
    status = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
    if isinstance(stop.code, str):
        print(stop.code, file=sys.stderr)
except BaseException:
    traceback.print_exc()
    status = 1
sys.stdout.flush()
sys.stderr.flush()
os._exit(status)
"""


def _script(name, root, *args, cwd=None, full_disk=False):
    """Run a program of planning/ from the folder `cwd`, with `root` as its dataset
    (None: the one it finds by itself)."""
    env = {k: v for k, v in os.environ.items() if k != "NFS_ROOT"}
    if root is not None:
        env["NFS_ROOT"] = str(root)
    if full_disk:
        env["FULL_DISK"] = "1"
    return subprocess.run([sys.executable, "-c", RUN, str(PLANNING / f"{name}.py"), *map(str, args)],
                          capture_output=True, text=True, env=env, cwd=cwd or root)


def _label_chunks(root):
    """Two archives with three clips each, the nearest car first."""
    distances = dict(zip(CLIPS, (4.0, 9.0, 14.0, 19.0, 24.0, 29.0)))
    return [_label_archive(root, chunk, {c: distances[c] for c in CLIPS[chunk * 3:chunk * 3 + 3]})
            for chunk in (0, 1)]


@pytest.mark.parametrize("runner", SCORES)
def test_label_runner_without_archives_keeps_the_scores(tmp_path, runner):
    archives = _label_chunks(tmp_path)
    run = _script(runner, tmp_path)
    expect(run.returncode == 0, f"first run: {run.stdout}{run.stderr}")
    before = (tmp_path / SCORES[runner]).read_bytes()
    for archive in archives:
        archive.unlink()
    run = _script(runner, tmp_path)
    expect((tmp_path / SCORES[runner]).read_bytes() == before, "the scores were overwritten")
    expect(run.returncode != 0 and str(tmp_path / LABELS) in run.stderr and "zip" in run.stderr,
           f"exit code {run.returncode}: {run.stderr}")


@pytest.mark.parametrize("runner", SCORES)
def test_label_runner_keeps_the_clips_of_a_broken_archive(tmp_path, runner):
    archives = _label_chunks(tmp_path)
    _script(runner, tmp_path)
    before = _rows(tmp_path / SCORES[runner])
    # one car comes closer than all others, and the other archive cannot be opened
    _label_archive(tmp_path, 0, {CLIPS[0]: 4.0, CLIPS[1]: 9.0, CLIPS[2]: 2.0})
    archives[1].write_bytes(archives[1].read_bytes()[:200])
    run = _script(runner, tmp_path)
    after = _rows(tmp_path / SCORES[runner])
    expect(sorted(after) == CLIPS, f"left in the file: {sorted(after)}")
    raw = "conflict_load" if runner == "conflict_runner" else "conflict"
    expect(all(after[c][raw] == before[c][raw] and after[c]["scored_at"] == before[c]["scored_at"]
               for c in CLIPS[3:]), "a clip of the broken archive changed its stored value")
    rank = "conflict_score" if runner == "conflict_runner" else "conflict_rank"
    order = sorted(CLIPS, key=lambda c: -after[c][rank])
    expect(order == [CLIPS[2], CLIPS[0], CLIPS[1], *CLIPS[3:]]
           and [round(after[c][rank], 4) for c in order] == [1.0, 0.8, 0.6, 0.4, 0.2, 0.0],
           "the ranks do not cover new and kept clips together: "
           f"{[(c[-1], after[c][rank]) for c in order]}")
    expect(run.returncode != 0 and archives[1].name in run.stderr,
           f"exit code {run.returncode} does not tell of {archives[1].name}: {run.stderr}")


@pytest.mark.parametrize("runner", SCORES)
def test_label_runner_that_can_read_nothing_keeps_the_scores(tmp_path, runner):
    archives = _label_chunks(tmp_path)
    _script(runner, tmp_path)
    before = (tmp_path / SCORES[runner]).read_bytes()
    for archive in archives:
        archive.write_bytes(b"not a zip")
    run = _script(runner, tmp_path)
    expect((tmp_path / SCORES[runner]).read_bytes() == before, "the scores were overwritten")
    expect(run.returncode != 0 and "was not written" in run.stderr, f"exit code {run.returncode}: {run.stderr}")


@pytest.mark.parametrize("runner", SCORES)
def test_label_runner_replaces_a_file_without_columns(tmp_path, runner):
    """What a run without label archives used to leave behind."""
    _label_chunks(tmp_path)
    (tmp_path / SCORES[runner]).parent.mkdir()
    pq.write_table(pa.table({}), tmp_path / SCORES[runner])
    run = _script(runner, tmp_path)
    expect(run.returncode == 0 and sorted(_rows(tmp_path / SCORES[runner])) == CLIPS,
           f"exit code {run.returncode}: {run.stdout}{run.stderr}")


@pytest.mark.parametrize("runner", SCORES)
def test_label_runner_forgets_withdrawn_clips(tmp_path, runner):
    """Rows of an earlier run are kept, but not those of a clip withdrawn since."""
    _label_chunks(tmp_path)
    _script(runner, tmp_path)
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn" / "list.csv").write_text(f"clip_id\n{CLIPS[4]}\n")
    run = _script(runner, tmp_path)
    expect(run.returncode == 0 and sorted(_rows(tmp_path / SCORES[runner])) == CLIPS[:4] + CLIPS[5:],
           f"exit code {run.returncode}: {sorted(_rows(tmp_path / SCORES[runner]))}")


def test_one_broken_label_file_is_named_and_the_others_are_scored(tmp_path):
    path = _label_archive(tmp_path, 0, dict.fromkeys(CLIPS[1:], 8.0))
    with zipfile.ZipFile(path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    with zipfile.ZipFile(path, "w") as archive:      # the first file of the first archive
        archive.writestr(f"{CLIPS[0]}.obstacle.offline.parquet", b"PAR1 cut off")
        for name, data in members.items():
            archive.writestr(name, data)
    for runner, scores in SCORES.items():
        run = _script(runner, tmp_path)
        expect((tmp_path / scores).exists() and sorted(_rows(tmp_path / scores)) == CLIPS[1:],
               f"{runner}: {run.stdout}{run.stderr}")
        expect(run.returncode != 0 and CLIPS[0] in run.stderr, f"{runner} exit {run.returncode}: {run.stderr}")


@pytest.mark.parametrize("first", [0, 1])
def test_label_file_without_boxes_is_an_empty_road(tmp_path, first):
    """The detector finds nothing on an empty road, which looks like the hardest case. The
    gate takes such a clip back to 0, if the behavioral file knows it as empty. The columns
    of the first label file say which axes there are, whether or not it holds boxes."""
    distance = {CLIPS[0]: 8.0, CLIPS[1]: None}
    _label_archive(tmp_path, 0, {c: distance[c] for c in (CLIPS[first], CLIPS[1 - first])})
    run = _script("behavioral_runner", tmp_path)
    expect(run.returncode == 0, f"{run.stdout}{run.stderr}")
    rows = _rows(tmp_path / SCORES["behavioral_runner"])
    axes = ("conflict", "multidir", "closing", "vru", "cls_div", "rare")
    expect(CLIPS[1] in rows and [rows[CLIPS[1]].get(a) for a in axes] == [0.0] * 6,
           f"row of the clip without boxes: {rows.get(CLIPS[1])}")
    expect({r["active_axes"] for r in rows.values()} == {",".join(axes)},
           f"axes in use: {[r['active_axes'] for r in rows.values()]}")
    _camera_file(tmp_path, "camera_perception.parquet", {c: 1.0 for c in CLIPS[:3]})
    run = _script("write_camera_gated", tmp_path)
    expect(run.returncode == 0, f"{run.stdout}{run.stderr}")
    gated = {c: r["low_conf"] for c, r in _rows(tmp_path / ".camera_perception/camera_gated.parquet").items()}
    # CLIPS[2] has no label file: nothing says that its road is empty
    expect(gated == {CLIPS[0]: 1.0, CLIPS[1]: 0.0, CLIPS[2]: 1.0}, f"gated: {gated}")
    expect("1 clips have no row" in run.stdout, run.stdout)


# --------------------------------------------------------------- planning diagnostic

@pytest.fixture
def drives(tmp_path):
    """One 10 s drive per clip, each with a harder turn than the one before it. `run` starts
    planning/runner.py on them."""
    folder = tmp_path / "labels/egomotion/egomotion.chunk_0001"
    folder.mkdir(parents=True)

    def write(clip, bend):
        seconds = [i / 15 for i in range(150)]
        pq.write_table(pa.table({"timestamp": [int(s * 1e6) for s in seconds], "x": [10.0 * s for s in seconds],
                                 "y": [bend * s * s for s in seconds]}), folder / f"{clip}.egomotion.parquet")

    for i, clip in enumerate(CLIPS):
        write(clip, 0.1 * (i + 1))
    return types.SimpleNamespace(
        write=write, folder=folder, file=tmp_path / ".planning/planning_shard_00_of_01.parquet",
        run=lambda *args, **options: _script("runner", tmp_path, "--egomotion-root", folder.parent, "--output-dir",
                                             tmp_path / ".planning", *args, **options))


def test_planning_run_over_a_part_keeps_the_other_clips(drives, tmp_path):
    run = drives.run()
    before = _rows(drives.file)
    expect(run.returncode == 0 and sorted(before) == CLIPS, f"exit code {run.returncode}: {run.stderr}")
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn/list.csv").write_text(f"clip_id\n{CLIPS[4]}\n")
    drives.write(CLIPS[0], 2.0)
    run = drives.run("--max-clips", 2, "--scale", 20)
    after = _rows(drives.file)
    expect(run.returncode == 0 and sorted(after) == CLIPS[:4] + CLIPS[5:], f"left in the file: {sorted(after)}")
    expect(after[CLIPS[0]]["cv_l2_3s_m"] > 10 * before[CLIPS[0]]["cv_l2_3s_m"], "the clip was not scored again")
    expect(all(after[c]["cv_l2_3s_m"] == before[c]["cv_l2_3s_m"] for c in (CLIPS[2], CLIPS[3], CLIPS[5])),
           "a clip that was not scored changed its stored value")
    expect(all(abs(r["planning_score"] - min(1.0, r["cv_l2_3s_m"] / 20)) < 1e-9 for r in after.values()),
           f"the scores have different scales: {after}")


def test_planning_run_names_the_files_it_cannot_read(drives):
    drives.run()
    before = _rows(drives.file)
    (drives.folder / f"{CLIPS[2]}.egomotion.parquet").write_bytes(b"PAR1 cut off")
    run = drives.run()
    expect(run.returncode != 0 and CLIPS[2] in run.stderr, f"exit code {run.returncode}: {run.stderr}")
    expect(_rows(drives.file)[CLIPS[2]] == before[CLIPS[2]], "the clip lost its stored score")


@pytest.mark.parametrize("trouble", ["no input", "full disk", "damaged scores"])
def test_planning_run_that_cannot_finish_leaves_the_file(drives, trouble):
    drives.run()
    if trouble == "no input":
        for path in drives.folder.iterdir():
            path.unlink()
    if trouble == "damaged scores":
        drives.file.write_bytes(b"PAR1 cut off")
    before = drives.file.read_bytes()
    run = drives.run(full_disk=trouble == "full disk")
    said = {"no input": "was not written", "full disk": "OSError", "damaged scores": "move the file away"}[trouble]
    expect(run.returncode != 0 and said in run.stderr, f"exit code {run.returncode}: {run.stderr}")
    expect(drives.file.read_bytes() == before and os.listdir(drives.file.parent) == [drives.file.name],
           "the stored file changed, or a part of a file was left behind")


# ------------------------------------------------------------------ camera perception

def _camera_file(root, name, low_conf, bgr=None, age=0):
    """A file as camera_perception_runner.py writes it: with `bgr`, or, as earlier
    versions did, without the column. `age` in days."""
    folder = root / ".camera_perception"
    folder.mkdir(exist_ok=True)
    table = pa.table({"clip_id": list(low_conf), "cam_max_conf": [1.0 - v for v in low_conf.values()],
                      "camera_low_conf": list(low_conf.values()), "cam_ndet": [1.0] * len(low_conf)})
    if bgr is not None:
        table = table.append_column("bgr_input", pa.array([bgr] * len(low_conf), pa.bool_()))
    pq.write_table(table, folder / name)
    stat = (folder / name).stat()
    os.utime(folder / name, (stat.st_atime, stat.st_mtime - age * 86400))


class _Detector:
    """Stands in for ultralytics.YOLO: keeps the frames it is given and finds one object,
    as sure as `confidence` says for that frame."""

    def __init__(self, confidence):
        self.frames, self.confidence = [], confidence

    def to(self, _device):
        return self

    def predict(self, frames, **_options):
        np = pytest.importorskip("numpy")
        self.frames.extend(frames)
        values = [np.array([self.confidence(f)], np.float32) for f in frames]
        column = [types.SimpleNamespace(cpu=lambda v=v: types.SimpleNamespace(numpy=lambda: v), shape=v.shape)
                  for v in values]
        return [types.SimpleNamespace(boxes=types.SimpleNamespace(conf=c, cls=c)) for c in column]


@pytest.fixture
def camera(tmp_path, monkeypatch):
    """The camera runner, started with the shard settings a test gives. Every clip has a
    readable video unless it is in `camera.broken`; the detector finds what
    `camera.confidence` says."""
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    state = types.SimpleNamespace(broken=set(), confidence=dict.fromkeys(CLIPS, 0.75), asked=[],
                                  file=lambda name="camera_perception": tmp_path / ".camera_perception" / f"{name}.parquet")
    detector = _Detector(lambda frame: state.confidence[CLIPS[int(frame[0, 0, 0])]])
    monkeypatch.setitem(sys.modules, "ultralytics", types.SimpleNamespace(YOLO=lambda _weights: detector))
    monkeypatch.setenv("NFS_ROOT", str(tmp_path))

    def run(shard=0, shards=1):
        monkeypatch.setenv("SHARD", str(shard))
        monkeypatch.setenv("NSHARDS", str(shards))
        spec = importlib.util.spec_from_file_location("camera_runner", PLANNING / "camera_perception_runner.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)

        def grab(mp4):
            clip = os.path.basename(mp4).split(".")[0]
            state.asked.append(clip)
            return [] if clip in state.broken else [np.full((2, 2, 3), CLIPS.index(clip), np.uint8)]

        monkeypatch.setattr(runner, "grab", grab)
        runner.main()

    state.run = run
    return state


def _low(rows):
    return {c: (r["camera_low_conf"], r.get("bgr_input")) for c, r in rows.items()}


def test_camera_runner_hands_the_detector_bgr_frames(tmp_path, monkeypatch):
    """ultralytics takes numpy frames in BGR order and swaps the channels itself."""
    np = pytest.importorskip("numpy")
    cv2 = pytest.importorskip("cv2")
    video = tmp_path / "camera" / CAMERA / "chunk" / f"{CLIPS[0]}.{CAMERA}.mp4"
    video.parent.mkdir(parents=True)
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 30, (64, 48))
    for _ in range(10):
        writer.write(np.full((48, 64, 3), (20, 20, 220), np.uint8))        # red, as OpenCV orders it
    writer.release()
    detector = _Detector(lambda frame: 0.75)
    monkeypatch.setitem(sys.modules, "ultralytics", types.SimpleNamespace(YOLO=lambda _weights: detector))
    monkeypatch.setenv("NFS_ROOT", str(tmp_path))
    spec = importlib.util.spec_from_file_location("camera_runner", PLANNING / "camera_perception_runner.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    runner.main()
    seen = [tuple(int(v) for v in f.mean(axis=(0, 1))) for f in detector.frames]
    expect(len(seen) == 3 and all(b < 60 and g < 60 and r > 180 for b, g, r in seen),
           f"a red picture reaches the detector as (blue, green, red) = {seen}")
    rows = _rows(tmp_path / ".camera_perception" / "camera_perception.parquet")
    expect(_low(rows) == {CLIPS[0]: (0.25, True)}, f"stored: {rows}")


def test_retired_camera_scorer_hands_the_detector_bgr_frames(monkeypatch):
    np = pytest.importorskip("numpy")
    from nvidia_ingestion import camera_perception_scorer as scorer

    # decord decodes to RGB: this picture is red
    monkeypatch.setattr(scorer, "sample_frames",
                        lambda _path, n_frames: np.full((n_frames, 4, 6, 3), (220, 20, 20), np.uint8))
    detector = _Detector(lambda frame: 0.75)
    row = scorer.score_clip(detector, CLIPS[0], "clip.mp4", n_frames=2, conf_threshold=0.25, device="cpu")
    seen = [tuple(int(v) for v in f[0, 0]) for f in detector.frames]
    expect(seen == [(20, 20, 220)] * 2, f"a red picture reaches the detector as (blue, green, red) = {seen}")
    expect(all(f.flags["C_CONTIGUOUS"] for f in detector.frames), "a frame is a view with negative strides")
    expect(row.get("bgr_input") is True, f"the row does not say what the detector was given: {row}")


def test_retired_camera_scorer_fills_in_and_keeps_the_rest(tmp_path, monkeypatch):
    """--skip-existing-glob leaves out clips that have a score, but not those whose score
    comes from swapped colours, and the output file keeps what is not scored again."""
    np = pytest.importorskip("numpy")
    from nvidia_ingestion import camera_perception_scorer as scorer

    _video_files(tmp_path, CLIPS[:4])
    pq.write_table(pa.table({"clip_id": CLIPS, "clip_is_valid": [True] * 6}), tmp_path / "clip_index.parquet")
    (tmp_path / ".perception").mkdir()
    shard = tmp_path / ".perception" / "perception_shard_00_of_01.parquet"
    pq.write_table(pa.table({"clip_id": CLIPS[:2] + CLIPS[4:5], "perception_score": [0.9] * 3,
                             "yolo_model": ["yolov8n.pt"] * 3}), shard)
    pq.write_table(pa.table({"clip_id": CLIPS[3:4], "perception_score": [0.8]}),
                   tmp_path / ".perception" / "bevfusion_shard_00.parquet")
    monkeypatch.setattr(scorer, "sample_frames", lambda _path, n_frames: np.zeros((n_frames, 4, 4, 3), np.uint8))
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(
        cuda=types.SimpleNamespace(is_available=lambda: False)))
    monkeypatch.setitem(sys.modules, "ultralytics", types.SimpleNamespace(
        YOLO=lambda _weights: _Detector(lambda frame: 0.75)))
    monkeypatch.setattr(sys, "argv", ["scorer", "--source-path", str(tmp_path), "--out-dir",
                                      str(tmp_path / ".perception"), "--skip-existing-glob",
                                      str(tmp_path / ".perception" / "*.parquet")])
    expect(scorer.main() == 0, "the fill-in run failed")
    kinds = {c: r.get("bgr_input") for c, r in _rows(shard).items()}
    # clip 3 has a BEVFusion score; clip 4 has no video any more
    expect(kinds == {CLIPS[0]: True, CLIPS[1]: True, CLIPS[2]: True, CLIPS[4]: False},
           f"rows after the fill-in run: {kinds}")
    shard.write_bytes(b"PAR1 cut off")
    expect(scorer.main() != 0 and shard.read_bytes() == b"PAR1 cut off", "a file that cannot be read was replaced")


def test_camera_runner_does_not_read_withdrawn_clips(camera, tmp_path):
    _video_files(tmp_path, CLIPS)
    _camera_file(tmp_path, "camera_perception.parquet", dict.fromkeys(CLIPS, 0.5))
    (tmp_path / ".withdrawn").mkdir()
    listed = tmp_path / ".withdrawn" / "list.csv"
    listed.write_text(f"clip_id\n{CLIPS[1]}\n")
    camera.run()
    expect(CLIPS[1] not in camera.asked, "the video of a withdrawn clip was opened")
    expect(sorted(_rows(camera.file())) == [CLIPS[0], *CLIPS[2:]],
           f"scores after the run: {sorted(_rows(camera.file()))}")
    # a list that cannot be read must not count as "nothing is withdrawn"
    camera.asked.clear()
    listed.write_text("clip\nx\n")
    with pytest.raises(ValueError, match="no clip_id column"):
        camera.run()
    expect(camera.asked == [], f"scored without the list: {camera.asked}")


def test_camera_runner_keeps_the_rows_it_cannot_replace(camera, tmp_path):
    _video_files(tmp_path, CLIPS[:5])
    _camera_file(tmp_path, "camera_perception.parquet", dict.fromkeys(CLIPS, 0.5))
    camera.broken = {CLIPS[2]}
    with pytest.raises(SystemExit) as stopped:
        camera.run()
    expect(CLIPS[2] in str(stopped.value.code), f"the clip is not named: {stopped.value.code}")
    new, old = (0.25, True), (0.5, False)
    # the last clip has no video now, the third cannot be decoded
    expect(_low(_rows(camera.file())) == {**dict.fromkeys(CLIPS, new), CLIPS[2]: old, CLIPS[5]: old},
           f"stored: {_low(_rows(camera.file()))}")
    camera.broken = set()
    camera.run()                                     # the next run scores it again
    expect(_low(_rows(camera.file()))[CLIPS[2]] == new, "the clip kept its old score")


def test_camera_runner_that_scores_nothing_keeps_the_file(camera, tmp_path):
    _camera_file(tmp_path, "camera_perception.parquet", dict.fromkeys(CLIPS, 0.5))
    before = camera.file().read_bytes()
    with pytest.raises(SystemExit, match="no videos under .*" + CAMERA):
        camera.run()
    _video_files(tmp_path, CLIPS)
    camera.broken = set(CLIPS)
    with pytest.raises(SystemExit, match="none of the 6 clips could be scored"):
        camera.run()
    expect(camera.file().read_bytes() == before, "the scores were overwritten")


def test_camera_shard_leaves_the_clips_of_another_shard_to_that_one(camera, tmp_path):
    """With another set of videos the clips spread over the shards in another way. A row
    left in the file of the old shard would compete with the new score of the clip."""
    _video_files(tmp_path, CLIPS[1:5])
    camera.run(0, 2)                                 # clips 1 and 3
    shard = camera.file("camera_perception_shard_00_of_02")
    expect(sorted(_rows(shard)) == [CLIPS[1], CLIPS[3]], f"first shard: {sorted(_rows(shard))}")
    _video_files(tmp_path, CLIPS)                    # now clips 0, 2 and 4
    camera.run(0, 2)
    expect(sorted(_rows(shard)) == [CLIPS[0], CLIPS[2], CLIPS[4]], f"first shard: {sorted(_rows(shard))}")


@pytest.fixture
def default_root(tmp_path):
    """The dataset where the planning scripts look for it from the working directory. For
    the tests of analyze_camera_perception.py, which needs numpy."""
    pytest.importorskip("numpy")
    root = tmp_path / "netai-e2e" / "nvidia-physicalai-av-subset"
    root.mkdir(parents=True)
    return root


def test_merging_camera_shards_prefers_scores_from_bgr_frames(default_root, tmp_path):
    """Shards of several runs lie side by side, and a shard can be missing."""
    root = default_root
    _camera_file(root, "camera_perception.parquet", dict.fromkeys(CLIPS, 0.1), age=30)
    _camera_file(root, "camera_perception_shard_00_of_06.parquet", dict.fromkeys(CLIPS[:2], 0.2), age=20)
    _camera_file(root, "camera_perception_shard_01_of_06.parquet", dict.fromkeys(CLIPS[2:4], 0.2), age=0)
    _camera_file(root, "camera_perception_shard_00_of_02.parquet", dict.fromkeys(CLIPS[1:3], 0.3), bgr=True, age=9)
    _camera_file(root, "camera_perception_shard_01_of_02.parquet", {CLIPS[2]: 0.4}, bgr=True, age=3)
    run = _script("analyze_camera_perception", root, cwd=tmp_path)
    expect(run.returncode == 0, f"{run.stdout}{run.stderr}")
    merged = _rows(root / ".camera_perception" / "camera_perception.parquet")
    expect(_low(merged) == {CLIPS[0]: (0.2, False), CLIPS[1]: (0.3, True), CLIPS[2]: (0.4, True),
                            CLIPS[3]: (0.2, False), CLIPS[4]: (0.1, False), CLIPS[5]: (0.1, False)},
           f"merged: {_low(merged)}")
    expect("4 of 6 were scored with red and blue swapped" in run.stdout, run.stdout)


def test_camera_comparison_leaves_out_clips_that_bevfusion_could_not_score(default_root, tmp_path):
    root = default_root
    _camera_file(root, "camera_perception_shard_00_of_01.parquet", {c: i / 10 for i, c in enumerate(CLIPS)})
    (root / ".perception_bevfusion").mkdir()
    pq.write_table(pa.table({"clip_id": CLIPS, "mean_max_conf": [0.9, 0.8, None, 0.6, 0.0, 0.4]}),
                   root / ".perception_bevfusion" / "bevfusion_shard_00_of_01.parquet")
    run = _script("analyze_camera_perception", None, cwd=tmp_path)
    expect(run.returncode == 0 and "common clips: 5" in run.stdout and ">>> ANALYSIS DONE" in run.stdout,
           f"exit code {run.returncode}: {run.stdout}{run.stderr[-600:]}")
    expect("1 more could not be scored" in run.stdout, run.stdout)


def test_darkness_analysis_leaves_out_clips_that_could_not_be_scored(spark_tables, tmp_path, monkeypatch, capsys):
    """BEVFusion stores no confidence for a clip without a usable frame. That is not the
    confidence 0.0 of a clip in which it found nothing."""
    monkeypatch.setattr(sys, "path", list(sys.path))      # the program puts its container path first
    spec = importlib.util.spec_from_file_location(
        "perceptual_axis_analysis", LAKEHOUSE / "nvidia_ingestion" / "perceptual_axis_analysis.py")
    analysis = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analysis)

    spark, cfg = spark_tables
    dark = {f"clip-{i:02d}": i / 11 for i in range(12)}
    spark.createDataFrame(
        [(c, v, json.dumps({"sub_scores": {"time_of_day": v, "conflict": 0.5}})) for c, v in [*dark.items(), ("unread", 0.4)]],
        "clip_id string, difficulty_score double, detail string",
    ).write.saveAsTable(f"spark_catalog.{cfg.nvidia.namespace_gold}.clip_scores")
    (tmp_path / ".perception").mkdir()
    pq.write_table(pa.table({
        "clip_id": [*dark, "unread"], "mean_n_detections": [12.0 * (1 - v) for v in dark.values()] + [None],
        "mean_max_conf": [1 - v for v in dark.values()] + [None], "driving_obj_count": [1.0] * 12 + [None],
        "perception_score": [*dark.values(), None],
    }), tmp_path / ".perception" / "bevfusion_shard_00_of_01.parquet")
    clusters = tmp_path / "clusters.csv"
    clusters.write_text("clip-03,pedestrians\n")
    monkeypatch.setattr(analysis, "CLUSTERS_FILE", str(clusters))
    monkeypatch.setattr(analysis, "NvidiaPipelineConfig", lambda: cfg)
    monkeypatch.setattr(analysis, "build_spark_session", lambda *_a, **_k: spark)
    analysis.main()
    out = capsys.readouterr().out
    expect("cohort n=12 (1 more clips could not be scored and are left out)" in out
           and "spearman(time_of_day, mean_max_conf)     = -1.000" in out and "ANALYSIS DONE" in out, out)


def test_gated_camera_scores_say_which_input_they_come_from(tmp_path):
    _label_chunks(tmp_path)
    _script("behavioral_runner", tmp_path)
    gated = tmp_path / ".camera_perception" / "camera_gated.parquet"
    _camera_file(tmp_path, "camera_perception.parquet", dict.fromkeys(CLIPS, 0.5))
    run = _script("write_camera_gated", tmp_path)
    expect(run.returncode == 0 and {r["bgr_input"] for r in _rows(gated).values()} == {False}
           and "6 clips were scored with red and blue swapped" in run.stdout, f"{run.stdout}{run.stderr}")
    _camera_file(tmp_path, "camera_perception.parquet", dict.fromkeys(CLIPS, 0.4), bgr=True)
    run = _script("write_camera_gated", tmp_path)
    expect(run.returncode == 0 and {r["bgr_input"] for r in _rows(gated).values()} == {True}
           and "swapped" not in run.stdout, f"{run.stdout}{run.stderr}")


@pytest.mark.parametrize("script, output", [
    *SCORES.items(),
    ("analyze_camera_perception", ".camera_perception/camera_perception.parquet"),
    ("write_camera_gated", ".camera_perception/camera_gated.parquet"),
])
def test_a_full_disk_leaves_the_stored_file(default_root, tmp_path, script, output):
    pytest.importorskip("resource")
    _label_chunks(default_root)
    _camera_file(default_root, "camera_perception_shard_00_of_01.parquet", dict.fromkeys(CLIPS, 0.5))
    for name in ("behavioral_runner", "analyze_camera_perception", script):
        _script(name, default_root, cwd=tmp_path)
    before = (default_root / output).read_bytes()
    files = sorted(os.listdir((default_root / output).parent))
    run = _script(script, default_root, cwd=tmp_path, full_disk=True)
    expect(run.returncode != 0 and "OSError" in run.stderr, f"exit code {run.returncode}: {run.stderr[-400:]}")
    expect((default_root / output).read_bytes() == before, "the stored file is damaged")
    expect(sorted(os.listdir((default_root / output).parent)) == files, "a part of a file was left behind")


def test_a_full_disk_leaves_the_camera_scores(camera, tmp_path, monkeypatch):
    _video_files(tmp_path, CLIPS)
    camera.run()
    before = camera.file().read_bytes()

    def full(_table, path, **_options):
        with open(path, "wb") as part:
            part.write(b"PAR1")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pq, "write_table", full)
    with pytest.raises(OSError, match="No space left"):
        camera.run()
    expect(camera.file().read_bytes() == before, "the stored file is damaged")
    expect(os.listdir(camera.file().parent) == [camera.file().name], "a part of a file was left behind")


def test_gating_without_its_inputs_says_which_program_writes_them(tmp_path):
    (tmp_path / ".camera_perception").mkdir()
    gated = tmp_path / ".camera_perception" / "camera_gated.parquet"
    gated.write_bytes(b"scores of an earlier run")
    run = _script("write_camera_gated", tmp_path)
    expect(run.returncode != 0 and "camera_perception_runner.py" in run.stderr
           and "analyze_camera_perception.py" in run.stderr, f"camera scores missing: {run.stderr}")
    _camera_file(tmp_path, "camera_perception.parquet", {CLIPS[0]: 0.5})
    run = _script("write_camera_gated", tmp_path)
    expect(run.returncode != 0 and "behavioral_runner.py" in run.stderr, f"behavioral file missing: {run.stderr}")
    pq.write_table(pa.table({}), tmp_path / ".camera_perception" / "camera_perception.parquet")
    run = _script("write_camera_gated", tmp_path)
    expect(run.returncode != 0 and "holds no clips" in run.stderr, f"empty camera file: {run.stderr}")
    expect(gated.read_bytes() == b"scores of an earlier run", "the earlier file was overwritten")


def test_rollout_triage_still_takes_the_camera_file_as_numbers(default_root, tmp_path, evaluation):
    """evaluation/skip.py uses the columns of camera_perception.parquet as numbers, and calls a
    clip complete when none of them is empty. A column of text would stop it, and one with
    gaps would take clips out of its "complete" subset. bgr_input says how the detector was
    fed: a model must not learn from that."""
    pytest.importorskip("pandas")
    skip = pytest.importorskip("skip")

    _camera_file(default_root, "camera_perception_shard_00_of_02.parquet", dict.fromkeys(CLIPS[:3], 0.5))
    _camera_file(default_root, "camera_perception_shard_01_of_02.parquet", dict.fromkeys(CLIPS[3:], 0.5), bgr=True)
    run = _script("analyze_camera_perception", default_root, cwd=tmp_path)
    expect(run.returncode == 0, f"{run.stdout}{run.stderr}")
    features = skip.build_features(str(default_root), [], [], None)
    columns = skip._feature_cols(features, "axes", "policy")
    expect("ax_camera_low_conf" in columns and features[columns].notna().all(axis=None),
           f"features with gaps:\n{features[columns]}")
    expect("ax_bgr_input" not in columns, f"features: {columns}")
    expect(features[columns].to_numpy(dtype=float).shape == (6, len(columns)), "not all numbers")
