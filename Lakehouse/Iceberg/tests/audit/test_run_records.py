"""What an evaluation run leaves behind: a score or a reason for every case that was asked for, and
what it takes to repeat the run or to score its plans again."""
import json
import multiprocessing
import subprocess
import sys
import types
import zipfile

import pytest

from .contracts import expect

SECOND = 1_000_000


def _scene(clip_id="clip", seconds=20, **changes):
    from scenario import AgentBox, EgoState, Scenario

    times = range(0, seconds * SECOND + 1, SECOND // 10)
    ego = [EgoState(t, 5.0 * t / SECOND, 0, 0, 5.0, 0) for t in times]
    track = [AgentBox(t, "actor", 5.0 * t / SECOND + 40, 6, 0, 4, 2, "car") for t in times]
    fields = {"ego": ego, "agents": {"actor": track}, "ego_length": 4, "ego_width": 2, **changes}
    return Scenario(clip_id, "synthetic", **fields)


def _cruise(obs):
    return [(5.0 * obs.dt_s * (k + 1), 0.0) for k in range(obs.n_steps)]


# ── a score or a reason ──────────────────────────────────────────────────────────────────

@pytest.fixture
def one_clip_for_each_reason(evaluation):
    """(adapter, policy): the name of each clip is the reason that its decisions end with."""
    import policies

    def load(clip):
        if clip == "load_failed":
            raise OSError("the share is gone")
        if clip in ("no_data", "withdrawn"):
            return None
        if clip == "no_actor_labels":
            return _scene(clip, agents={}, actors_missing="there is no archive")
        if clip == "no_actors":
            return _scene(clip, agents={})
        if clip == "clip_failed":
            return _scene(clip, agents={"actor": ["not a box"]})
        if clip == "score_failed":
            return _scene(clip, ego_length=None)
        return _scene(clip, seconds=5 if clip == "too_short" else 20)

    def plan(obs):
        if obs.clip_id == "plan_failed":
            raise ValueError("no such camera")
        if obs.clip_id == "no_images":
            raise policies.NoPlan("nothing was recorded at that time", "no_images")
        return {"no_plan": None, "short_plan": _cruise(obs)[:3],
                "bad_plan": [(float("nan"), 0.0)] * obs.n_steps}.get(obs.clip_id, _cruise(obs))

    adapter = types.SimpleNamespace(name="synthetic", load=load, blocked=lambda: frozenset({"withdrawn"}))
    return adapter, types.SimpleNamespace(name="probe", plan=plan)


@pytest.mark.parametrize("workers", [1, 2])
def test_every_case_that_was_asked_for_ends_as_a_score_or_a_reason(one_clip_for_each_reason, monkeypatch, workers):
    import evaluator

    # Workers that are forked have the adapter and the policy already: neither can be pickled.
    monkeypatch.setattr(multiprocessing, "Pool", multiprocessing.get_context("fork").Pool)
    adapter, policy = one_clip_for_each_reason
    whole_clips = ["withdrawn", "load_failed", "no_data", "no_actor_labels", "no_actors", "too_short", "clip_failed"]
    decisions = ["no_images", "plan_failed", "no_plan", "short_plan", "bad_plan", "score_failed"]
    clips, dropped = ["good-1", *whole_clips, *decisions, "good-2"], []
    rows = evaluator.evaluate(policy, adapter, clips, workers=workers, dropped=dropped)
    expect({r["clip_id"] for r in rows} == {"good-1", "good-2"}, f"scored: {rows}")
    found = {clip: [(d["reason"], d["t0_us"] is None) for d in dropped if d["clip_id"] == clip] for clip in clips}
    expected = {"good-1": [], "good-2": [], **{c: [(c, True)] for c in whole_clips},
                **{c: [(c, False)] * 3 for c in decisions}}
    expect(found == expected, f"reasons: {found}")
    expect(all(d["detail"] for d in dropped if d["reason"] in evaluator.ERRORS), f"errors without a text: {dropped}")


def test_a_decision_outside_the_recording_gets_a_reason(evaluation):
    """The times of a suite are given from outside, so they can lie anywhere."""
    import evaluator

    sc, policy = _scene(), types.SimpleNamespace(name="probe", plan=_cruise)
    seen = {}
    for t0 in (0, 5, 16, 17):
        row = evaluator.score_decision(policy, sc, t0 * SECOND, horizon_s=4.0, dt_s=0.5)
        seen[t0] = (row["status"], row["reason"])
    expect(seen == {0: ("dropped", "no_history"), 5: ("scored", None), 16: ("scored", None),
                    17: ("dropped", "not_covered")}, f"{seen}")
    longer = evaluator.score_decision(policy, sc, 16 * SECOND, horizon_s=6.0, dt_s=0.5)
    expect(longer["reason"] == "not_covered" and "ego motion" in longer["detail"], f"{longer}")


def test_no_reason_is_left_without_a_test(evaluation):
    import evaluator

    here = {"withdrawn", "load_failed", "no_data", "no_actor_labels", "no_actors", "too_short", "clip_failed",
            "no_images", "plan_failed", "no_plan", "short_plan", "bad_plan", "score_failed", "no_history",
            "not_covered"}
    here |= {"simulation_failed", "undrivable"}               # in test_closed_loop.py and test_run_suite.py
    expect(set(evaluator.REASONS) == here, f"new or gone: {set(evaluator.REASONS) ^ here}")
    expect(evaluator.ERRORS | evaluator.POLICY_FAULTS <= here, "a group names a reason that does not exist")


@pytest.mark.parametrize("damage", ["no archive", "not in the archive", "cut off", "not an archive"])
def test_missing_labels_are_not_an_empty_road(tmp_path, evaluation, monkeypatch, damage):
    pytest.importorskip("pyarrow")
    import adapters
    import evaluator

    from .test_scoring import CLIP, _northbound

    _northbound(tmp_path)
    monkeypatch.setattr(adapters.NvidiaAdapter, "_CLIP_CACHE", str(tmp_path / "clip_list.json"))
    folder = tmp_path / "labels/obstacle.offline"
    folder.mkdir(parents=True)
    archive = folder / "obstacle.offline.chunk_0001.zip"
    if damage == "not an archive":
        archive.write_bytes(b"half a download")
    elif damage != "no archive":
        with zipfile.ZipFile(archive, "w") as out:
            name = CLIP if damage == "cut off" else "another-clip"
            out.writestr(f"{name}.obstacle.offline.parquet", b"PAR1 cut off")
    dropped = []
    rows = evaluator.evaluate(types.SimpleNamespace(name="probe", plan=_cruise),
                              adapters.NvidiaAdapter(str(tmp_path)), [CLIP], dropped=dropped)
    expect(not rows and [d["reason"] for d in dropped] == ["no_actor_labels"], f"{rows}, {dropped}")
    expect("obstacle.offline.chunk_0001.zip" in dropped[0]["detail"], f"does not say which file: {dropped}")


def test_a_missing_list_of_scenes_is_an_error(tmp_path, evaluation, monkeypatch):
    pytest.importorskip("pyarrow")
    import episodes

    monkeypatch.setattr(episodes, "SIM_SCENES", str(tmp_path / "sim_scenes.csv"))
    with pytest.raises(SystemExit, match="sim_scenes.csv is missing.*--no-nurec"):
        episodes.nurec_scenes()


# ── what it takes to repeat a run ────────────────────────────────────────────────────────

@pytest.fixture
def run(tmp_path, evaluation, monkeypatch, capsys):
    """run_eval.py on the synthetic dataset. Returns its clips, its decisions and its metadata."""
    pq = pytest.importorskip("pyarrow.parquet")
    import run_eval

    def start(*arguments):
        out, decisions = tmp_path / "results.parquet", tmp_path / "decisions.parquet"
        monkeypatch.setattr(sys, "argv", ["run_eval.py", "--dataset", "synthetic", "--out", str(out),
                                          "--per-decision", str(decisions), *arguments])
        run_eval.main()
        return (pq.read_table(out).to_pylist(), pq.read_table(decisions).to_pylist(),
                json.loads((tmp_path / "results.runmeta.json").read_text()), capsys.readouterr().out)

    return start


def test_a_row_names_what_made_it(run):
    import provenance

    started = provenance.now()
    clips, decisions, meta, _ = run("--policy", "constant_velocity", "--limit", "3")
    code = provenance.code()
    expect(len(clips) == 3 and len(decisions) == 9, f"{len(clips)} clips, {len(decisions)} decisions")
    for row in (*clips, *decisions, meta):
        expect(row["policy_spec"] == "constant_velocity" and row["policy"] == "constant_velocity", f"{row}")
        expect(row["code_sha"] == code["code_sha"] and row["code_sha256"] == code["code_sha256"], f"{row}")
        expect(row["machine"] == provenance.machine()["machine"] and row["machine"], f"{row}")
        expect(started <= row["evaluated_at"] <= provenance.now(), f"{row['evaluated_at']}")
        expect(row["evaluator_version"] == 3 and row["checkpoint_sha256"] is None, f"{row}")
    expect(meta["command"][1:3] == ["--dataset", "synthetic"], f"{meta['command']}")


def test_the_metadata_lists_every_clip_without_a_score(run, monkeypatch):
    import synthetic

    build = synthetic._build

    def damaged(clip_id):
        sc = build(clip_id)
        return sc if clip_id != "lead-02" else types.SimpleNamespace(**{**vars(sc), "actors_missing": "no labels"})

    monkeypatch.setattr(synthetic, "_build", damaged)
    clips, _, meta, out = run("--policy", "constant_velocity", "--limit", "4")
    expect(meta["clips_requested"] == 4 and meta["clips_scored"] == 3 == len(clips), f"{meta['clips_scored']}")
    expect(meta["dropped"] == [{"clip_id": "lead-02", "t0_us": None, "reason": "no_actor_labels",
                                "detail": "no labels"}], f"{meta['dropped']}")
    expect(meta["dropped_by_reason"] == {"no_actor_labels": 1}, f"{meta['dropped_by_reason']}")
    expect("1 x the labels of the other road users are missing" in out, f"not said: {out[-600:]}")


def test_stored_plans_can_be_scored_again(run):
    import evaluator
    from synthetic import SyntheticAdapter

    _, decisions, meta, _ = run("--policy", "reactive_idm", "--limit", "15")
    adapter = SyntheticAdapter()
    for row in decisions:
        again = evaluator.score_plan(adapter.load(row["clip_id"]), row["t0_us"], row["plan"],
                                     row["horizon_s"], row["dt_s"])
        expect({k: again[k] for k in evaluator.SCORES} == {k: row[k] for k in evaluator.SCORES},
               f"{row['episode_id']}: {row} scored again: {again}")
    expect(min(row["nc"] for row in decisions) < 1.0, "a test without a collision shows little")


def test_the_same_weights_are_recognized_wherever_they_lie(tmp_path, evaluation):
    import provenance

    first, second = tmp_path / "a", tmp_path / "somewhere/else"
    for folder in (first, second):
        (folder / "part").mkdir(parents=True)
        (folder / "model.pt").write_bytes(b"weights")
        (folder / "part/config.json").write_text("{}")
    hashed = provenance.tree_hash([str(first)])
    expect(hashed == provenance.tree_hash([str(second)]), "the hash depends on the place")
    (second / "part/config.json").write_text("{ }")
    expect(hashed != provenance.tree_hash([str(second)]), "a change went unnoticed")
    (second / "part/config.json").write_text("{}")
    (second / "model.pt").rename(second / "other.pt")
    expect(hashed != provenance.tree_hash([str(second)]), "another name went unnoticed")
    with pytest.raises(FileNotFoundError):
        provenance.tree_hash([str(tmp_path / "gone.pt")])

    policy = types.SimpleNamespace(checkpoint_files=[str(first / "model.pt")])
    expect(provenance.weights(policy)["sha256"] == provenance.tree_hash([str(first / "model.pt")]), "weights")
    expect(provenance.weights(types.SimpleNamespace()) == {}, "weights of a policy without any")


def test_hugging_face_files_are_not_read_again(tmp_path, evaluation, monkeypatch):
    """Their cache keeps large files under their own hash. Reading 60 GB again would take minutes."""
    import hashlib

    import provenance

    data = b"many gigabytes"
    name = hashlib.sha256(data).hexdigest()
    (tmp_path / "blobs").mkdir()
    (tmp_path / "blobs" / name).write_bytes(data)
    (tmp_path / "snapshot").mkdir()
    (tmp_path / "snapshot/model.safetensors").symlink_to(tmp_path / "blobs" / name)
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy/model.safetensors").write_bytes(data)
    expected = provenance.tree_hash([str(tmp_path / "copy")])
    monkeypatch.setattr(provenance, "file_hash", lambda path: pytest.fail(f"read {path}"))
    expect(provenance.tree_hash([str(tmp_path / "snapshot")]) == expected, "cache and copy differ")


def test_the_memory_is_what_the_process_has_taken(evaluation, monkeypatch):
    import provenance

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    with open("/proc/self/status") as fh:
        most_kb = next(int(line.split()[1]) for line in fh if line.startswith("VmHWM"))
    said = provenance.memory()
    expect(list(said) == ["ram_gb"] and abs(said["ram_gb"] - 1.024 * most_kb / 1e6) < 0.05, f"{said} and {most_kb} kB")

    cuda = types.SimpleNamespace(is_available=lambda: True, device_count=lambda: 2, max_memory_reserved=lambda gpu: (3e9, 1.5e9)[gpu])
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=cuda))
    expect(provenance.memory()["gpu_gb"] == 4.5, f"of both GPUs: {provenance.memory()}")
    cuda.max_memory_reserved = lambda gpu: 1 / 0
    said = provenance.memory()
    expect("gpu_gb" not in said and said["problem"].startswith("ZeroDivisionError") and said["ram_gb"], f"{said}")


def test_the_commit_says_when_the_code_was_changed(tmp_path, evaluation, monkeypatch):
    import provenance

    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.org",
                                     *a], check=True, capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(provenance, "HERE", str(tmp_path))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    (tmp_path / "metrics.py").write_text("LIMIT = 1\n")
    expect(provenance.code()["code_sha"] is None, "a commit without a repository")
    hashed = provenance.code()["code_sha256"]
    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "first")
    expect(provenance.commit() == git("rev-parse", "HEAD"), f"{provenance.commit()}")
    (tmp_path / "metrics.py").write_text("LIMIT = 2\n")
    expect(provenance.commit() == git("rev-parse", "HEAD") + "-dirty", f"{provenance.commit()}")
    expect(provenance.code()["code_sha256"] != hashed, "the changed code has the same hash")
