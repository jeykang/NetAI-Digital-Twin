"""Cosmos augmentation: what is selected, what the gate concludes, what a failed or
interrupted run keeps, and which baseline a Cosmos axis has to beat."""
import base64
import functools
import importlib.util
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from .contracts import LAKEHOUSE, expect

CAMERA = "camera_front_wide_120fov"


def _film(path, frames):
    """Write a video whose frames are (sky level, agents): the top half carries the
    sky brightness and the bottom half the number of agents a detector would find."""
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 30, (64, 48))
    if not writer.isOpened():
        pytest.skip("MP4 encoder unavailable")
    for sky, agents in frames:
        frame = np.full((48, 64, 3), sky, np.uint8)
        frame[24:] = agents * 40
        writer.write(frame)
    writer.release()


def _detector(frame, thr=0.3):
    """Stand-in for YOLO on the films above: agents from the bottom half, and a
    confidence that falls as the picture gets darker."""
    return int(round(float(frame[30:].mean()) / 40)), round(float(frame[:16].mean()) / 255, 3)


@pytest.fixture
def safety(monkeypatch):
    pytest.importorskip("cv2")
    detector_module = types.ModuleType("ultralytics")
    detector_module.YOLO = object
    monkeypatch.setitem(sys.modules, "ultralytics", detector_module)
    from cosmos_augmentation import safety as module

    monkeypatch.setattr(module, "_ndet", _detector)
    return module


# Review finding: a clip with no detections in the original could only be "not harder" or "hallucination"
def test_gate_needs_a_baseline(tmp_path, safety):
    films = {"empty": (240, 0), "two": (240, 2), "two_dark": (40, 2), "three_dark": (40, 3)}
    for name, frame in films.items():
        _film(tmp_path / f"{name}.mp4", [frame] * 100)

    def verdict(day, aug):
        return safety.hallucination_gate(str(tmp_path / f"{day}.mp4"), str(tmp_path / f"{aug}.mp4"))

    for aug in ("empty", "two_dark"):
        result = verdict("empty", aug)
        expect(result["verdict"] == "no_baseline" and not result["passed"] and not result["harder"],
               f"original without detections vs {aug}: {result}")
    expect(verdict("two", "two_dark")["verdict"] == "keep", f"{verdict('two', 'two_dark')}")
    expect(verdict("two", "two")["verdict"] == "not_harder", f"{verdict('two', 'two')}")
    added = verdict("two", "three_dark")
    expect(added["verdict"] == "hallucination" and not added["passed"], f"{added}")
    (tmp_path / "broken.mp4").write_bytes(b"not a video")
    expect(verdict("two", "broken")["verdict"] == "unreadable", "unreadable variant got a verdict")


# Review finding: the window was chosen on one frame the gate never looks at
def test_window_is_chosen_on_the_frames_the_gate_compares(tmp_path, safety):
    # three agents in the first second only, two agents between frames 200 and 330
    frames = [(240, 3 if i <= 20 else 2 if 200 <= i <= 330 else 0) for i in range(600)]
    _film(tmp_path / "clip.mp4", frames)
    start, agents, fps = safety.find_agent_window(str(tmp_path / "clip.mp4"))
    at_gate = [frames[start + k][1] for k in safety.GATE_IDXS]
    expect(all(count == 2 for count in at_gate) and agents == 2.0,
           f"window at {start}: agents at the gate frames {at_gate}, reported {agents}")
    expect(fps == pytest.approx(30.0), f"fps {fps}")

    _film(tmp_path / "start_only.mp4", [(240, 3 if i <= 20 else 0) for i in range(600)])
    _, agents, _ = safety.find_agent_window(str(tmp_path / "start_only.mp4"))
    expect(agents == 0, f"a window the gate would find empty was reported with {agents} agents")


# Review finding: "easy daytime" clips were never checked for daylight
def test_selection_keeps_daytime_clips_only(tmp_path, safety, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "cosmos_augmentation"))
    monkeypatch.setitem(sys.modules, "safety", safety)
    import select_easy_clips as selection

    day, night, empty, busy = (f"{c * 8}-0000-0000-0000-{c * 12}" for c in "abcd")
    withdrawn = "a87729de-9b43-4e2c-834c-4695ae82c8e4"
    videos = tmp_path / "camera" / CAMERA / f"{CAMERA}.chunk_0001"
    videos.mkdir(parents=True)
    for clip, frame in ((day, (230, 3)), (night, (25, 3)), (empty, (230, 0)), (withdrawn, (230, 3))):
        _film(videos / f"{clip}.{CAMERA}.mp4", [frame] * 150)
    (tmp_path / ".behavioral").mkdir()
    pq.write_table(
        pa.table({"clip_id": [night, day, empty, busy, withdrawn],
                  "behavioral_score": [0.01, 0.05, 0.10, 0.90, 0.0]}),
        tmp_path / ".behavioral" / "behavioral_shard_00_of_01.parquet")

    candidates = selection.easy_candidates(str(tmp_path))
    expect([c[0] for c in candidates] == [night, day, empty],
           f"candidates (easiest first, on disk, not withdrawn): {[c[0][:8] for c in candidates]}")
    selected, passed_over = selection.select(candidates, n=9, max_check=60)
    expect([e["clip"] for e in selected] == [day], f"selected {[e['short'] for e in selected]}")
    expect(passed_over == {"few agents": 1, "not daytime": 1}, f"passed over: {passed_over}")
    expect(selected[0]["sky_value"] > 200 and selected[0]["window_agents"] == 3.0, f"{selected[0]}")


def test_empty_roads_do_not_use_up_the_probes(tmp_path, safety, monkeypatch):
    """behavioral_runner.py gives a clip without actors 0 on every axis, so empty roads come
    first in the order of the score. None of them has anything that a variant could obscure."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "cosmos_augmentation"))
    monkeypatch.setitem(sys.modules, "safety", safety)
    import select_easy_clips as selection

    clips = [f"{i:08d}-0000-0000-0000-{i:012d}" for i in range(5)]
    videos = tmp_path / "camera" / CAMERA / f"{CAMERA}.chunk_0001"
    videos.mkdir(parents=True)
    for clip in clips:
        (videos / f"{clip}.{CAMERA}.mp4").write_bytes(b"")
    (tmp_path / ".behavioral").mkdir()
    pq.write_table(pa.table({"clip_id": clips, "behavioral_score": [0.02, 0.02, 0.02, 0.1, 0.9],
                             "multidir": [0.0, 0.0, 0.0, 1.0, 3.0]}),
                   tmp_path / ".behavioral" / "behavioral_shard_00_of_01.parquet")
    candidates = [clip for clip, _score, _mp4 in selection.easy_candidates(str(tmp_path))]
    expect(candidates == [clips[3]], f"candidates: {candidates}")


# Review finding: staging again deleted every finished output on the cluster
def test_restaging_keeps_finished_outputs(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "cosmos_augmentation"))
    import stage_batch

    home, specs = tmp_path / "cluster", tmp_path / "specs"
    specs.mkdir()
    manifest = [{"clip": f"{s}-uuid", "short": s, "cond": c, "window_start": 100, "fps": 30.0}
                for s, c in (("aaaaaaaa", "night"), ("bbbbbbbb", "rain"), ("cccccccc", "fog"))]
    for e in manifest:
        (specs / f"{e['short']}_{e['cond']}.json").write_text(json.dumps({"prompt": e["cond"]}))
    for e in manifest[:2]:                       # two variants finished before the job ended
        done = home / "batch_out" / f"{e['short']}_{e['cond']}"
        done.mkdir(parents=True)
        (done / "output.mp4").write_bytes(b"video")
    (home / "batch_1.out").write_text("log")

    def stage(**kwargs):
        script = stage_batch.reconcile_script(manifest, str(specs), home=str(home), **kwargs)
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout.split("\n")

    def finished():
        return sorted(p.parent.name for p in (home / "batch_out").glob("*/output.mp4"))

    expect(sorted(filter(None, stage())) == ["UNTRACKED aaaaaaaa_night", "UNTRACKED bbbbbbbb_rain"],
           "outputs from before tracking were not reported")
    expect(finished() == ["aaaaaaaa_night", "bbbbbbbb_rain"], f"first staging removed outputs: {finished()}")
    expect(sorted(filter(None, stage())) == ["KEPT aaaaaaaa_night", "KEPT bbbbbbbb_rain"], "second staging")
    expect(finished() == ["aaaaaaaa_night", "bbbbbbbb_rain"] and (home / "batch_1.out").exists(),
           f"staging again removed outputs: {finished()}")

    manifest[0]["window_start"] = 250            # the same clip, another window: its video is stale
    (specs / "bbbbbbbb_rain.json").write_text(json.dumps({"prompt": "heavier rain"}))
    expect(sorted(filter(None, stage())) == ["CHANGED aaaaaaaa_night", "CHANGED bbbbbbbb_rain"],
           "changed inputs were not noticed")
    expect(finished() == [], f"outputs of changed inputs were kept: {finished()}")

    (home / "batch_out" / "cccccccc_fog").mkdir(parents=True)
    (home / "batch_out" / "cccccccc_fog" / "output.mp4").write_bytes(b"video")
    stage(fresh=True)
    expect(finished() == [] and not (home / "batch_1.out").exists(), "--fresh left outputs or logs")
    expect(len(list((home / "batch_stamps").iterdir())) == 3, "inputs are not tracked after --fresh")


@pytest.fixture
def stage(tmp_path, monkeypatch):
    """stage_batch.main() against a directory that plays the cluster: the remote commands run
    in bash, `singularity` "trims" by noting the start second, and `sbatch` does what the job
    does. stage(windows) returns the exit code or message; `.videos()` are the outputs."""
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "cosmos_augmentation"))
    import stage_batch

    here, home, tools = (tmp_path / name for name in ("cosmos_augmentation", "cluster", "bin"))
    for folder in (here / "batch_specs", home, tools):
        folder.mkdir(parents=True)
    (tmp_path / "cosmos_batch.sbatch").write_text("the job")
    (tools / "singularity").write_text("""#!/bin/bash
while [ "$1" != ffmpeg ]; do shift; done        # ffmpeg -y -ss SECOND -i IN -frames:v 121 OUT
grep -q damaged "$6" && { echo half > "$9"; exit 1; }
echo "$(cat "$6") from second $4" > "$9"
""")
    (tools / "sbatch").write_text("""#!/bin/bash
[ -f full ] && { echo "sbatch: error: the queue is full" >&2; exit 1; }
for spec in batch_specs/*.json; do
  name=$(basename "$spec" .json); mkdir -p "batch_out/$name"
  [ -f "batch_out/$name/output.mp4" ] || cp "batch_inputs/${name%_*}_121.mp4" "batch_out/$name/output.mp4"
done
echo "Submitted batch job 7"
""")
    for tool in tools.iterdir():
        tool.chmod(0o755)

    def run(command, timeout=180):
        done = subprocess.run(["bash", "-c", command], cwd=home, capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
        return done.stdout, done.stderr

    monkeypatch.setitem(sys.modules, "cluster", types.SimpleNamespace(
        run=run, put=lambda local, remote: shutil.copy(local, remote)))
    monkeypatch.setattr(stage_batch, "HERE", str(here))
    monkeypatch.setattr(stage_batch, "H", str(home))

    def stage(windows, *options, damaged=()):
        manifest = []
        for short, start in windows.items():
            (tmp_path / f"{short}.mp4").write_text("damaged" if short in damaged else short)
            (here / "batch_specs" / f"{short}_fog.json").write_text('{"prompt": "fog"}')
            manifest.append({"clip": f"{short}-uuid", "short": short, "cond": "fog", "fps": 30.0,
                             "window_start": start, "local_mp4": str(tmp_path / f"{short}.mp4")})
        (here / "batch_manifest.json").write_text(json.dumps(manifest))
        try:
            stage_batch.main(list(options))
        except SystemExit as stopped:
            return stopped.code
        return 0

    stage.videos = lambda: {p.parent.name: p.read_text().strip()
                            for p in home.glob("batch_out/*/output.mp4")}
    stage.queue_full = lambda full: (home / "full").touch() if full else (home / "full").unlink()
    return stage


def test_a_window_that_cannot_be_trimmed_stays_out_of_the_job(stage, capsys):
    expect(stage({"aaaaaaaa": 0, "bbbbbbbb": 0}) == 0, "staging failed")
    first = {f"{s}_fog": f"{s} from second 0.000" for s in ("aaaaaaaa", "bbbbbbbb")}
    expect(stage.videos() == first, f"videos: {stage.videos()}")

    # another window for both clips and a third clip; two uploads are damaged, one of them
    # that of the clip which has no video yet
    later = {"aaaaaaaa": 300, "bbbbbbbb": 300, "cccccccc": 300}
    code = stage(later, damaged=["aaaaaaaa", "cccccccc"])
    left_out = capsys.readouterr().out.split("NOT in the job")[-1]
    expect(code == 1 and "aaaaaaaa_fog" in left_out and "cccccccc_fog" in left_out,
           f"exit code {code} although two windows could not be trimmed: {left_out}")
    expect(stage.videos() == {**first, "bbbbbbbb_fog": "bbbbbbbb from second 10.000"},
           f"videos after the failed trims: {stage.videos()}")

    # the clips are repaired: their videos must come from the window in the manifest
    expect(stage(later) == 0, "staging the repaired clips failed")
    expect(stage.videos() == {f"{s}_fog": f"{s} from second 10.000" for s in later},
           f"a video of the earlier window is taken for the new one: {stage.videos()}")


def test_nothing_is_discarded_or_submitted_when_no_window_can_be_trimmed(stage):
    stage({"aaaaaaaa": 0})
    videos = stage.videos()
    for options in ([], ["--fresh"]):
        code = stage({"aaaaaaaa": 300}, *options, damaged=["aaaaaaaa"])
        expect("nothing was submitted" in str(code) and stage.videos() == videos,
               f"exit {code!r}, videos {stage.videos()}")


def test_a_job_that_the_cluster_refuses_is_reported(stage):
    stage.queue_full(True)
    code = stage({"aaaaaaaa": 0})
    expect("the queue is full" in str(code) and stage.videos() == {}, f"exit {code!r}")
    stage.queue_full(False)
    expect(stage({"aaaaaaaa": 0}) == 0 and len(stage.videos()) == 1, "staging again did not work")


# Review finding: the password was sent to whichever host answered
def test_cluster_login_requires_a_known_host_key(tmp_path, monkeypatch):
    paramiko = pytest.importorskip("paramiko")
    from cosmos_augmentation import cluster

    host_key, other_key = paramiko.RSAKey.generate(2048), paramiko.RSAKey.generate(2048)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    port = listener.getsockname()[1]
    passwords, transports = [], []

    class Server(paramiko.ServerInterface):
        def get_allowed_auths(self, username):
            return "password"

        def check_auth_password(self, username, password):
            passwords.append(password)
            return paramiko.AUTH_SUCCESSFUL

    def serve():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            transport = paramiko.Transport(connection)
            transport.add_server_key(host_key)
            transports.append(transport)
            try:
                transport.start_server(server=Server())
            except Exception:
                pass

    threading.Thread(target=serve, daemon=True).start()
    known = tmp_path / "known_hosts"
    monkeypatch.setenv("HOME", str(tmp_path))            # no system known_hosts
    monkeypatch.setattr(cluster, "load_env", lambda: {
        "CLUSTER_HOST": "127.0.0.1", "CLUSTER_PORT": str(port), "CLUSTER_USER": "someone",
        "CLUSTER_PASS": "the-password", "CLUSTER_KNOWN_HOSTS": str(known)})
    try:
        known.write_text("")
        with pytest.raises(cluster.HostKeyError, match="not in ~/.ssh/known_hosts"):
            cluster.client()
        known.write_text(f"[127.0.0.1]:{port} ssh-rsa {other_key.get_base64()}\n")
        with pytest.raises(cluster.HostKeyError, match="differs from the one on record"):
            cluster.client()
        expect(passwords == [], f"the password went to an unverified host {len(passwords)} time(s)")

        known.write_text(f"[127.0.0.1]:{port} ssh-rsa {host_key.get_base64()}\n")
        connection = cluster.client()
        connection.close()
        expect(passwords == ["the-password"], "the known host was not logged in to")
    finally:
        listener.close()
        for transport in transports:
            transport.close()


@pytest.fixture
def cosmos_backend(monkeypatch):
    """A local HTTP server that answers each request with the next queued (status, body)."""
    queue, seen, sent = [], [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            sent.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.do_GET()

        def do_GET(self):
            status, body = queue.pop(0)
            seen.append(status)
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    yield types.SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", queue=queue,
                                seen=seen, sent=sent)
    server.shutdown()
    server.server_close()


def _cosmos_client(url):
    from cosmos_augmentation.config import CosmosConfig
    from cosmos_augmentation.generate import CosmosClient

    config = CosmosConfig()
    config.backend, config.endpoint, config.model, config.max_retries = "nim", url, "text2world", 3
    return CosmosClient(config)


# Review finding: POST requests were never retried, and a reply without a video ended the run
def test_generation_retries_and_survives_a_reply_without_video(cosmos_backend):
    pytest.importorskip("pyspark")
    pytest.importorskip("requests")
    from cosmos_augmentation.extract import ClipRecord
    from cosmos_augmentation.generate import CosmosResponseError, generate_variations

    video = {"b64_video": base64.b64encode(b"mp4 bytes").decode()}
    client = _cosmos_client(cosmos_backend.url)

    cosmos_backend.queue[:] = [(503, {"detail": "warming up"}), (200, video)]
    expect(client.text2world("a road") == b"mp4 bytes", "the retried request returned no video")
    expect(cosmos_backend.seen == [503, 200], f"requests made: {cosmos_backend.seen}")

    cosmos_backend.queue[:] = [(200, {"status": "queued"})]
    with pytest.raises(CosmosResponseError, match="no video in the response"):
        client.text2world("a road")

    del cosmos_backend.seen[:]
    cosmos_backend.queue[:] = [(200, {"error": "content filtered"}), (200, video), (200, {"b64_video": ""})]
    clip = ClipRecord(clip_id="clip-A", split="train", source_table="lake.gold.Clip")
    made = generate_variations(client, clip, None, ["foggy", "rainy", "night"])
    expect([(v.variation, v.video_bytes, v.source_table) for v in made]
           == [("rainy", b"mp4 bytes", "lake.gold.Clip")], f"variations generated: {made}")
    expect(cosmos_backend.seen == [200, 200, 200], "a failed variation stopped the others")


@pytest.mark.parametrize("status", [502, 504])
def test_a_generation_that_may_be_running_is_not_started_again(cosmos_backend, status):
    pytest.importorskip("pyspark")
    requests = pytest.importorskip("requests")
    # a gateway answers 502 or 504 about a request that it has passed on
    cosmos_backend.queue[:] = [(status, {}), (200, {"b64_video": "bXA0"})]
    with pytest.raises(requests.HTTPError):
        _cosmos_client(cosmos_backend.url).text2world("a road")
    expect(cosmos_backend.seen == [status], f"requests made: {cosmos_backend.seen}")


def test_only_a_request_that_was_never_sent_is_repeated_after_an_error():
    pytest.importorskip("pyspark")
    pytest.importorskip("requests")
    from urllib3 import exceptions as errors

    rules = _cosmos_client("https://cosmos").session.get_adapter("https://cosmos").max_retries
    for error in (errors.NewConnectionError(None, "refused"), errors.ConnectTimeoutError("no answer")):
        rules.increment("POST", "/v1/infer", error=error)       # returns: there is a next attempt
    for error in (errors.ReadTimeoutError(None, None, "no answer in time"),
                  errors.ProtocolError("connection closed"),
                  errors.SSLError("the encrypted stream broke off")):
        try:
            rules.increment("POST", "/v1/infer", error=error)
        except errors.MaxRetryError:
            continue
        expect(False, f"after '{error}' the generation is requested again")


def test_a_backend_that_gives_no_usable_answer_is_not_ready(cosmos_backend):
    pytest.importorskip("pyspark")
    pytest.importorskip("requests")
    client = _cosmos_client(cosmos_backend.url)
    client.session = client._build_session(1)                   # one repeat, without a pause
    cosmos_backend.queue[:] = [(503, {}), (200, {})]
    expect(client.health_check() is True, "a backend that answers 200 is not ready")
    cosmos_backend.queue[:] = [(503, {"detail": "loading"})] * 2
    expect(client.health_check() is False, "a backend that is still loading is ready")
    client.config.endpoint = "cosmos:8000"                      # http:// forgotten
    expect(client.health_check() is False, "an address without http:// is ready")
    with socket.socket() as silent:                             # accepts, never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        client.config.endpoint = f"http://127.0.0.1:{silent.getsockname()[1]}"
        get = client.session.get
        client.session.get = lambda url, timeout: get(url, timeout=0.2)
        expect(client.health_check() is False, "a backend that does not answer is ready")


@pytest.mark.parametrize("name", ["transfer", "transfer2.5", "video2world"])
def test_a_model_that_needs_a_video_never_gets_the_prompt_alone(cosmos_backend, monkeypatch, name):
    pytest.importorskip("pyspark")
    pytest.importorskip("requests")
    pytest.importorskip("boto3")
    from cosmos_augmentation import cosmos_runner as runner
    from cosmos_augmentation.config import API_CATALOG_MODELS
    from cosmos_augmentation.extract import ClipRecord
    from cosmos_augmentation.generate import generate_variations

    clip = ClipRecord(clip_id="clip-A", split="train")
    client = _cosmos_client(cosmos_backend.url)
    monkeypatch.setattr(runner, "build_spark_session", lambda cfg: pytest.fail("Spark was started"))
    monkeypatch.setattr(sys, "argv", ["cosmos_runner", "generate"])
    for model in (name, API_CATALOG_MODELS[name].rsplit("/", 1)[-1]):      # short and full name
        client.config.model = model
        cosmos_backend.queue[:] = [(200, {"b64_video": "bXA0"})] * 2
        with pytest.raises(ValueError, match=f"'{model}' works on an input video"):
            generate_variations(client, clip, None, ["foggy"])
        expect(cosmos_backend.sent == [], f"sent for {model}: {cosmos_backend.sent}")
        made = generate_variations(client, clip, "dmlkZW8=", ["foggy"])
        expect([v.model for v in made] == [model] and cosmos_backend.sent.pop().get("video") == "dmlkZW8=",
               f"{model} did not get the input video")

        # the command has no input video to give, and says so before it starts Spark
        monkeypatch.setenv("COSMOS_MODEL", model)
        with pytest.raises(SystemExit) as stopped:
            runner.main()
        expect(stopped.value.code == 1, f"exit code {stopped.value.code} for {model}")


# Review finding: nothing was stored until every clip had been generated
def test_each_clip_is_stored_as_soon_as_it_is_generated(monkeypatch):
    pytest.importorskip("pyspark")
    pytest.importorskip("requests")
    pytest.importorskip("boto3")
    from cosmos_augmentation import cosmos_runner as runner
    from cosmos_augmentation.extract import ClipRecord

    stored, fail_on = [], {"store": None, "generate": None}

    class Ingester:
        def __init__(self, spark, cfg):
            pass

        def write_metadata(self, videos):
            if videos[0] == fail_on["store"]:
                raise OSError("MinIO unreachable")
            stored.append(videos[0])
            return len(videos)

        def write_lineage(self, videos):
            return len(videos)

    def generate(client, clip, input_video_b64, variations, seed):
        if clip.clip_id == fail_on["generate"]:
            raise KeyboardInterrupt          # the job is killed while this clip is generating
        return [clip.clip_id]

    monkeypatch.setattr(runner, "build_spark_session", lambda cfg: types.SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr(runner, "create_namespace", lambda spark, cfg: None)
    monkeypatch.setattr(runner, "extract_clips",
                        lambda spark, cfg: [ClipRecord(clip_id=c, split="train") for c in "ABC"])
    monkeypatch.setattr(runner, "CosmosClient", lambda cfg: types.SimpleNamespace(health_check=lambda: True))
    monkeypatch.setattr(runner, "CosmosResultIngester", Ingester)
    monkeypatch.setattr(runner, "generate_variations", generate)
    cfg = types.SimpleNamespace(cosmos=types.SimpleNamespace(
        backend="nim", model="text2world", variations=["foggy"], max_clips=0,
        infer_url="http://cosmos/v1/infer", endpoint="http://cosmos", seed=None))
    tracker = types.SimpleNamespace(begin=lambda *a: None, end=lambda **kw: None)

    fail_on["generate"] = "C"
    with pytest.raises(KeyboardInterrupt):
        runner.cmd_generate(cfg, tracker)
    expect(stored == ["A", "B"], f"stored before the run died: {stored}")

    # a clip that cannot be stored costs that clip, not the run, and the run reports it
    del stored[:]
    fail_on.update(generate=None, store="B")
    with pytest.raises(SystemExit) as stopped:
        runner.cmd_generate(cfg, tracker)
    expect(stopped.value.code == 1 and stored == ["A", "C"], f"exit {stopped.value.code}, stored {stored}")


@pytest.mark.parametrize("failing, code", [([], 0), (["rainy"], 1), (["foggy", "rainy"], 1)])
def test_the_exit_code_tells_whether_every_variation_was_made(tmp_path, monkeypatch, failing, code):
    pytest.importorskip("pyspark")
    pytest.importorskip("requests")
    pytest.importorskip("boto3")
    from cosmos_augmentation import cosmos_runner as runner
    from cosmos_augmentation.extract import ClipRecord

    ingester = types.SimpleNamespace(write_metadata=len, write_lineage=len)
    monkeypatch.setattr(runner, "build_spark_session", lambda cfg: types.SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr(runner, "create_namespace", lambda spark, cfg: None)
    monkeypatch.setattr(runner, "extract_clips", lambda spark, cfg: [ClipRecord(clip_id="A", split="train")])
    monkeypatch.setattr(runner, "CosmosResultIngester", lambda spark, cfg: ingester)
    monkeypatch.setattr(runner, "generate_variations", lambda client, clip, input_video_b64, variations, seed:
                        [v for v in variations if v not in failing])
    results = tmp_path / "benchmark.json"
    monkeypatch.setattr(runner, "BenchmarkTracker",
                        functools.partial(runner.BenchmarkTracker, output_path=str(results)))
    monkeypatch.setattr(sys, "argv", ["cosmos_runner", "generate", "--backend", "api-catalog",
                                      "--api-key", "key", "--model", "text2world",
                                      "--variations", "foggy,rainy"])
    try:
        runner.main()
        ended = 0
    except SystemExit as stopped:
        ended = stopped.code
    expect(ended == code, f"exit code {ended} with failing variations {failing}")
    steps = {step["step"]: step["rows_out"] for step in json.loads(results.read_text())[0]["steps"]}
    expect(steps["generate_variations"] == 2 - len(failing), f"measurements recorded: {steps}")


def test_the_production_baseline_is_the_difficulty_that_gold_uses(tmp_path, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    pytest.importorskip("pyspark")
    from nvidia_ingestion.edge_case_scorer import compute_scene_score, rank_normalize

    rng = random.Random(0)
    clips = [f"clip-{i:02d}" for i in range(80)]
    conflict = rank_normalize([rng.random() for _ in clips])
    camera, sky = [rng.random() for _ in clips], [rng.uniform(0, 255) for _ in clips]

    def write(path, **columns):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table({"clip_id": clips, **columns}), tmp_path / path)

    write(".conflict/part.parquet", conflict_score=conflict)
    write(".camera_perception/camera_gated.parquet", low_conf=camera)
    write(".sky/part.parquet", sky_value=sky)
    write("metadata/data_collection.parquet", hour_of_day=[12] * 80, month=[6] * 80, country=["Germany"] * 80)
    gate = tmp_path / "gate.json"
    gate.write_text(json.dumps([{"clip": c, "score": rng.random(), "ood": i % 2 == 0}
                                for i, c in enumerate(clips)]))

    script = LAKEHOUSE / "planning" / "cosmos3_reason" / "analyze_axis.py"
    spec = importlib.util.spec_from_file_location("analyze_axis_under_test", script)
    analysis = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(LAKEHOUSE))
    monkeypatch.setitem(sys.modules, "cosmos3_scorer", types.SimpleNamespace(ROOT=str(tmp_path)))
    spec.loader.exec_module(analysis)
    baselines = []
    monkeypatch.setattr(analysis, "boot_delta", lambda axis, base, labels: baselines.append(base) or (0, 0))
    monkeypatch.setattr(sys, "argv", ["analyze_axis.py", str(gate)])
    analysis.main()

    perceptual = rank_normalize([
        compute_scene_score(12, "summer", "Germany", {}, conflict_score=c, camera_low_conf_score=low,
                            month=6, sky_value=value)[1]["perceptual_camera_raw"]
        for c, low, value in zip(conflict, camera, sky)])
    gold = [1 - (1 - c) * (1 - p) for c, p in zip(conflict, perceptual)]
    apart = max(abs(a - b) for a, b in zip(baselines[-1], gold))
    expect(apart < 1e-9, f"the PRODUCTION baseline is up to {apart:.3f} away from Gold's difficulty")
