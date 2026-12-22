"""Cosmos augmentation: what is selected, what the gate concludes, and what a
failed or interrupted run keeps."""
import base64
import json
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
    """A local HTTP server that answers each POST with the next queued (status, body)."""
    queue, seen = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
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
    yield types.SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", queue=queue, seen=seen)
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
