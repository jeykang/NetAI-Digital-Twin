"""A run on a suite ends with every case once, however often it was stopped, or it says what is missing."""
import json
import math
import os
import re
import signal
import subprocess
import sys

import pytest

from .contracts import LAKEHOUSE, expect

pytest.importorskip("grpc")
pytest.importorskip("numpy")
pytest.importorskip("yaml")
pq = pytest.importorskip("pyarrow.parquet")

CLIPS = ["lead-01", "braking-02", "standing-03", "crossing-04", "bend-05"]
HERE = str(LAKEHOUSE / "evaluation")


@pytest.fixture
def suite(evaluation):
    import suites
    from synthetic import SyntheticAdapter

    return suites.build(SyntheticAdapter(), "five", "open_loop", CLIPS)


@pytest.fixture
def driven(evaluation):
    import suites
    from synthetic import SyntheticAdapter

    return suites.build(SyntheticAdapter(), "driven", "closed_loop_tracks", CLIPS)


def _identity(row):
    return row["episode_id"], row["seed"]


def _store(sc, path, file):
    """A drive in a file, as alpasim_drive.py writes it: where the scene lies and on its clock."""
    import alpasim_scene

    np = pytest.importorskip("numpy")
    at, names = alpasim_scene.placement(sc), sorted(sc.agents)
    actors = np.full((len(names), len(path), 3), np.nan)
    for m, name in enumerate(names):
        there = {box.t_us: (box.x - at.x, box.y - at.y, box.yaw) for box in sc.agents[name]}
        for n, (t_us, *_) in enumerate(path):
            actors[m, n] = there.get(t_us, np.nan)
    os.makedirs(os.path.dirname(file), exist_ok=True)
    np.savez_compressed(file, t_us=np.array([row[0] + at.later_us for row in path]), names=np.array(names, str), actors=actors,
                        ego=np.array([[x - at.x, y - at.y, yaw] for _, x, y, yaw in path]),
                        labels=np.array([sc.agents[name][0].label for name in names], str),
                        sizes=np.array([(sc.agents[name][0].length, sc.agents[name][0].width) for name in names], float).reshape(-1, 2))


def fake_drives(calls=None, broken=frozenset(), faults=frozenset(), why="simulation_failed"):
    """In the place of closed_loop.drives: the policy keeps speed and heading, or drives the recorded way. `broken`
    are episodes that the simulator cannot finish, or cannot so many times, or that get no score because of `why`. `faults` are those
    that the policy ends itself."""
    broken = dict(broken) if isinstance(broken, dict) else dict.fromkeys(broken, math.inf)

    def drives(adapter, cases, *, policy, folder, drive_s, **how):
        import closed_loop
        import evaluator

        for case in cases:
            if calls is not None:
                calls.append((case["episode_id"], case["seed"]))
            sc, reason, detail = evaluator.load_clip(adapter, case["clip_id"])
            if sc is None or broken.get(case["episode_id"], 0) > 0:
                broken[case["episode_id"]] = broken.get(case["episode_id"], 0) - 1
                yield {**case, "status": "dropped", "reason": reason or why, "detail": detail or "ValueError: it turns"}
                continue
            start, path = sc.ego_at(case["takeover_us"]), []
            for t in range(case["takeover_us"], case["takeover_us"] + round(drive_s * 1e6) + 1, 100_000):
                e, s = sc.ego_at(t), (t - case["takeover_us"]) / 1e6
                path.append([t, start.x + s * start.vx, start.y + s * start.vy, start.yaw] if policy == "constant_velocity"
                            else [t, e.x, e.y, e.yaw])
            fault = "plan_failed" if case["episode_id"] in faults else None
            path = path[:20] if fault else path
            drive = os.path.join("drives", closed_loop._file_name(f"{case['episode_id']}-{case['seed']}") + ".npz")
            _store(sc, path, os.path.join(folder, drive))
            yield {**case, "status": "scored", "reason": None, "detail": None, **closed_loop.score_drive(
                sc, case["takeover_us"], drive_s, path, fault=fault), "path": path, "plans": 120, "plan_s": 0.1, "drive": drive}
    return drives


@pytest.fixture
def pretend(evaluation, monkeypatch):
    """A closed loop without AlpaSim and without a policy server: pretend(calls, broken, faults, why). There is nobody to ask, so
    the policy does not go through the input check."""
    import contextlib

    import check_inputs
    import closed_loop
    import run_suite

    real = run_suite._policy

    @contextlib.contextmanager
    def policy(sheet, level, asked, **where):
        if level == "open_loop":
            with real(sheet, level, asked, **where) as there:
                yield there
        else:
            yield None, sheet["name"], {"name": sheet["name"], "machine": "test"}

    check = check_inputs.policy
    monkeypatch.setattr(check_inputs, "policy", lambda asker, sheet, *what, **how: check(asker, sheet, *what, **how) if asker else {
        "kind": "policy", "name": sheet["name"], "findings": [], "made_at": "", "folder": ""})
    monkeypatch.setattr(run_suite, "_policy", policy)
    monkeypatch.setattr(run_suite, "_alpasim_version", lambda python: "none")
    return lambda *how, **more: monkeypatch.setattr(closed_loop, "drives", fake_drives(*how, **more))


def test_a_run_holds_every_case_and_what_it_was_made_with(suite, tmp_path):
    import evaluator
    import policies
    import registry
    import run_suite
    from synthetic import SyntheticAdapter

    done = run_suite.run(suite, "route_idm", runs=str(tmp_path))
    expect(done["complete"] and [r["episode_id"] for r in done["rows"]] == [c["episode_id"] for c in suite["cases"]], f"{done}")
    stored = pq.read_table(os.path.join(done["folder"], "cases.parquet"))
    expect(stored.to_pylist() == done["rows"] and stored.num_rows == 15, "the table is another run")
    expect(stored.column_names == list(run_suite.columns("open_loop")), f"{stored.column_names}")
    expect(not any(str(kind) == "null" for kind in stored.schema.types), "a column without a type cannot be landed")
    for row, case in zip(done["rows"], suite["cases"]):
        here = evaluator.score_decision(policies.RouteIDM(), SyntheticAdapter().load(case["clip_id"]), case["t0_us"],
                                        horizon_s=4.0, dt_s=0.5)
        expect(abs(row["score"] - here["mf_pdms"]) < 1e-5 and row["failed"] == (here["nc"] < 1), f"{row} {here}")
        expect(row["drive_id"] == case["clip_id"] and row["situation"] == case["clip_id"][:-3], f"{row}")
    with open(os.path.join(done["folder"], "run.json")) as fh:
        record = json.load(fh)
    expect(record["complete"] and record["cases"] == record["scored"] == 15 and not record["missing"], f"{record}")
    expect(record["fingerprint"] == registry.fingerprint(registry.policy("route_idm")) and record["horizon_s"] == 4.0
           and record["suite_sha256"] == suite["sha256"] and record["code_sha256"] == record["policy_code_sha256"], f"{record}")
    expect(abs(record["summary"]["score"] - sum(r["score"] for r in done["rows"]) / 15) < 1e-12, f"{record['summary']}")
    expect([(x["class"], x["drives"], x["cases"]) for x in record["classes"]] == [("all", 5, 15), *(
        (name, 1, 3) for name in ("bend", "braking", "crossing", "lead", "standing"))], f"{record['classes']}")


KILLED = """
import os, signal, sys, run_suite
real, calls, last = os.fsync, 0, int(sys.argv[1])
def fsync(fd):
    global calls
    calls += 1
    real(fd)
    if calls == last:
        os.kill(os.getpid(), signal.SIGKILL)
os.fsync = fsync
run_suite.main(sys.argv[2:])
"""


def test_a_run_that_was_killed_goes_on_where_it_was(suite, tmp_path):
    """Three times, once in the middle of a line. In the end it is the run that was never stopped."""
    import run_suite
    import suites

    file = suites.save(suite, str(tmp_path / "suites"))
    command = ["--suite", file, "--policy", "replay_human", "--runs", str(tmp_path / "runs")]
    environment, held = {**os.environ, "PYTHONPATH": HERE}, []
    for last in (1, 5, 7):                                      # the first two are for suite.json and run.json
        child = subprocess.run([sys.executable, "-c", KILLED, str(last), *command], env=environment, capture_output=True, text=True)
        expect(child.returncode == -signal.SIGKILL, f"{child.returncode} {child.stdout} {child.stderr}")
        folder, = (tmp_path / "runs").iterdir()
        held.append(len(run_suite.rows_of(str(folder))))
        with open(folder / "rows.jsonl", "a") as fh:
            fh.write('{"episode_id": "lead-01:deci')
        record = json.loads((folder / "run.json").read_text()) if (folder / "run.json").exists() else {"complete": False}
        expect(not (folder / "cases.parquet").exists() and not record["complete"], "half a run looks like a whole one")
    expect(held == [0, 3, 8], f"{held}")
    child = subprocess.run([sys.executable, os.path.join(HERE, "run_suite.py"), *command], capture_output=True, text=True)
    expect(child.returncode == 0 and "7 of 15 cases to do" in child.stdout, f"{child.stdout} {child.stderr}")
    lines = (folder / "rows.jsonl").read_text().splitlines()
    expect(len(lines) == 15 == len({_identity(json.loads(line)) for line in lines}), "a case is missing or there twice")
    whole = run_suite.run(suite, "replay_human", runs=str(tmp_path / "other"))
    timed = ("plan_s", "finished_at")
    resumed = pq.read_table(folder / "cases.parquet").to_pylist()
    expect([{k: v for k, v in r.items() if k not in timed} for r in resumed]
           == [{k: v for k, v in r.items() if k not in timed} for r in whole["rows"]], "another result than without a stop")
    expect(len(json.loads((folder / "run.json").read_text())["started"]) == 3, "when it was worked on, and where")


def test_a_finished_run_is_only_reported(suite, tmp_path, monkeypatch):
    import evaluator
    import run_suite

    first = run_suite.run(suite, "replay_human", runs=str(tmp_path))
    monkeypatch.setattr(evaluator, "score_decision", lambda *a, **k: pytest.fail("it runs again"))
    second = run_suite.run(suite, "replay_human", runs=str(tmp_path))
    expect(second == first, "the report differs from the run")
    # a run from before there were results per class gets them now
    record = os.path.join(first["folder"], "run.json")
    with open(record) as fh:
        before = json.load(fh)
    with open(record, "w") as fh:
        json.dump({**{k: v for k, v in before.items() if k != "classes"}, "situations": {}}, fh)
    third = run_suite.run(suite, "replay_human", runs=str(tmp_path))
    expect(third["classes"] == first["classes"] and len(third["classes"]) == 6, f"{third.get('classes')}")
    with open(record) as fh:
        expect(json.load(fh)["classes"] == first["classes"], "they are not stored")


def test_what_can_change_a_score_makes_another_run(suite, evaluation, tmp_path, monkeypatch):
    import evaluator
    import policies
    import provenance
    import registry
    import run_suite
    import suites
    from synthetic import SyntheticAdapter

    def run(suite=suite, policy="replay_human", **how):
        return run_suite.run(suite, policy, runs=str(tmp_path), **how)["run_id"]

    ids = {"as it is": run(), "another horizon": run(horizon_s=3.0), "another step": run(step_s=0.1), "a gate": run(registration="x"),
           "another suite": run(suites.build(SyntheticAdapter(), "five", "open_loop", CLIPS[:2]))}
    expect(run() == ids["as it is"] == run(workers=1, parallel=3), "the same run has another name")
    sheet = registry.policy("replay_human")
    changes = {
        "other code": (provenance, "code", lambda: {"code_sha": None, "code_sha256": "0"}),
        "another evaluator": (evaluator, "EVALUATOR_VERSION", 99),
        "another sheet": (registry, "fingerprint", lambda sheet: "0"),
        "other weights": (provenance, "weights", lambda policy: {"files": ["w"], "sha256": "0"}),
        "random numbers": (registry, "policy", lambda name: {**sheet, "seeded": True})}
    for what, (module, name, value) in changes.items():
        with monkeypatch.context() as m:
            m.setattr(module, name, value)
            ids[what] = run()
            if what == "random numbers":
                ids["more seeds"] = run(seeds=2)
    del ids["random numbers"]                                   # with one seed, nothing has changed
    expect(len(set(ids.values())) == len(ids), f"{ids}")
    expect(isinstance(policies.load(sheet["code"]), policies.ReplayHuman), "the sheet is about another policy")


def test_the_hash_of_the_code_covers_all_of_it_that_can_change_a_score(evaluation):
    """A new module has to be put on one of the two sides."""
    import ast

    import provenance

    here, seen, todo = LAKEHOUSE / "evaluation", set(), ["run_suite.py", *provenance.SCORING_CODE]
    while todo:
        name = todo.pop()
        if name in seen or not (here / name).exists():
            continue
        seen.add(name)
        for node in ast.walk(ast.parse((here / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                todo += [f"{alias.name}.py" for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                todo.append(f"{node.module}.py")
    # Suites, training manifests and sheets have hashes of their own. run_suite.py hands out cases and writes down what comes back.
    # The input check says whether anything is scored, and not how high.
    rest = {"provenance.py", "registry.py", "run_suite.py", "suites.py", "manifests.py", "check_inputs.py", "check_dataset.py",
            "check_images.py", "check_policy.py", "drive.py", "findings.py", "classes.py", "intervals.py"}
    expect(seen == {*provenance.SCORING_CODE, *rest}, f"on neither side: {seen - rest - set(provenance.SCORING_CODE)}")


def test_failing_counts_and_what_the_evaluation_could_not_do_does_not(suite, tmp_path, monkeypatch, capsys):
    """An error of the policy is a failure. A missing image is none: the case is tried again."""
    import evaluator
    import run_suite

    ids, real, bad = [c["episode_id"] for c in suite["cases"]], evaluator.score_decision, {}

    def score_decision(policy, sc, t0_us, **how):
        reason = bad.get(evaluator.episode_id(sc.clip_id, t0_us, True))
        row = real(policy, sc, t0_us, **how)
        return row if reason is None else {**row, "status": "dropped", "reason": reason, "detail": "test", **dict.fromkeys(evaluator.SCORES)}

    monkeypatch.setattr(evaluator, "score_decision", score_decision)
    bad.update({ids[0]: "plan_failed", ids[4]: "short_plan", ids[7]: "no_images", ids[9]: "clip_failed"})
    first = run_suite.run(suite, "replay_human", runs=str(tmp_path))
    rows = {r["episode_id"]: r for r in first["rows"]}
    expect(not first["complete"] and first["missing"] == {"no_images": 1, "clip_failed": 1}, f"{first['missing']}")
    expect(first["policy_faults"] == {"plan_failed": 1, "short_plan": 1} and first["scored"] == 13, f"{first}")
    expect(all(rows[ids[i]]["failed"] is True and rows[ids[i]]["score"] == 0.0 for i in (0, 4)), "failing pays off")
    expect(all(rows[ids[i]]["failed"] is None and rows[ids[i]]["score"] is None for i in (7, 9)), "a verdict without evidence")
    expect(not os.path.exists(os.path.join(first["folder"], "cases.parquet")), "half a run looks like a whole one")
    run_suite.report([first])
    said = capsys.readouterr().out
    expect("INCOMPLETE" in said and "1 x the images that the policy needs do not exist for this decision (to be repeated)" in said, said)
    bad.clear()
    second = run_suite.run(suite, "replay_human", runs=str(tmp_path))
    expect(second["complete"] and second["policy_faults"] == {"plan_failed": 1, "short_plan": 1}, "a failure can be repeated until it is gone")
    expect("2 of 15 cases to do" in capsys.readouterr().out, "more than what was missing")


def test_a_clip_that_is_gone_is_left_out_and_one_that_has_changed_ends_the_run(suite, tmp_path, monkeypatch):
    import dataclasses

    import run_suite
    import suites
    from synthetic import SyntheticAdapter

    class Less(SyntheticAdapter):
        def load(self, clip_id):
            return None if clip_id == "bend-05" else super().load(clip_id)

        def blocked(self):
            return {"bend-05"}

    class Other(SyntheticAdapter):
        def load(self, clip_id):
            sc = super().load(clip_id)
            return dataclasses.replace(sc, ego_width=sc.ego_width + 0.1) if clip_id == "standing-03" else sc

    monkeypatch.setattr(run_suite, "get_adapter", lambda name: Less())
    done = run_suite.run(suite, "replay_human", runs=str(tmp_path / "less"))
    expect(done["complete"] and done["withdrawn"] == 3 and done["scored"] == 12, f"{done}")
    monkeypatch.setattr(run_suite, "get_adapter", lambda name: Other())
    with pytest.raises(suites.SuiteError, match="standing-03 is not what it was"):
        run_suite.run(suite, "replay_human", runs=str(tmp_path / "other"))
    folder, = (tmp_path / "other").iterdir()
    expect(not json.loads((folder / "run.json").read_text())["complete"] and len(run_suite.rows_of(str(folder))) == 6, "it went on")


def test_a_policy_that_is_not_set_up_right_is_not_judged(evaluation, tmp_path, monkeypatch):
    import policies
    import registry
    import run_suite
    import suites
    from synthetic import SyntheticAdapter

    suite, sheet = suites.load("synthetic-open"), registry.policy("replay_human")

    class Broken(policies.ReplayHuman):
        def plan(self, obs, sc=None):
            raise MemoryError("the GPU is full")

    with monkeypatch.context() as m:
        m.setattr(policies, "load", lambda code: Broken())
        with pytest.raises(run_suite.RunError, match="all of the first 10 cases.*the GPU is full"):
            run_suite.run(suite, "replay_human", runs=str(tmp_path))
    folder, = tmp_path.iterdir()
    expect(len(run_suite.rows_of(str(folder))) == 10, "it did not stop")
    done = run_suite.run(suite, "replay_human", runs=str(tmp_path))
    expect(done["folder"] == str(folder) and done["complete"] and not done["policy_faults"], "the ten still count")
    expect(sheet["needs"]["recording"] and len(SyntheticAdapter().list_clips()) == 60, "test setup")


def test_only_one_process_works_on_a_run(suite, tmp_path):
    import run_suite

    done = run_suite.run(suite, "replay_human", runs=str(tmp_path))
    with run_suite._alone(done["folder"]):
        with pytest.raises(run_suite.RunError, match="another process"):
            run_suite.run(suite, "replay_human", runs=str(tmp_path))
    run_suite.run(suite, "replay_human", runs=str(tmp_path))


def test_several_processes_give_the_same_result(suite, tmp_path):
    import run_suite

    one, two = (run_suite.run(suite, "route_idm", workers=n, runs=str(tmp_path / str(n))) for n in (1, 2))
    same = [{k: v for k, v in r.items() if k not in ("plan_s", "finished_at")} for r in one["rows"]]
    expect(same == [{k: v for k, v in r.items() if k not in ("plan_s", "finished_at")} for r in two["rows"]], "they differ")
    expect(one["run_id"] == two["run_id"], "how it runs is part of what it is")


def test_what_cannot_be_compared_is_not_run(suite, driven, tmp_path, monkeypatch):
    import registry
    import run_suite

    def refused(suite, policy, why, **how):
        with pytest.raises(run_suite.RunError, match=why):
            run_suite.run(suite, policy, runs=str(tmp_path), **how)

    refused(driven, "image_follower", "drives by images")
    refused(suite, "vavam", "photographs")
    refused(suite, "route_idm", "room for plans of 6.4 s, not 7 s", horizon_s=7.0)
    sheet = registry.policy("image_follower")
    camera = {**sheet["needs"]["cameras"]["camera_front"], "images": 9, "every_s": 0.5}
    slow = {**sheet, "returns": {"horizon_s": 3.0, "step_s": 0.5}}
    monkeypatch.setattr(registry, "policy", lambda name: {
        "long": {**sheet, "needs": {**sheet["needs"], "cameras": {"camera_front": camera}}}, "slow": slow}[name])
    refused(suite, "long", "looks 4 s back, five only has 3.5 s")
    refused(suite, "slow", "plans 3 s ahead, not 4 s", horizon_s=4.0)
    refused(suite, "slow", "0.5 s apart", step_s=0.2)
    expect(run_suite.plan_length(suite, slow) == {"horizon_s": 3.0, "step_s": 0.5}, "a policy that plans less is asked for less")
    expect(not list(tmp_path.iterdir()), "something ran")


def test_drives_are_repeated_only_when_the_simulator_failed(driven, tmp_path, pretend, monkeypatch):
    import registry
    import run_suite

    sheet = {**registry.policy("constant_velocity"), "seeded": True}
    monkeypatch.setattr(registry, "policy", lambda name: sheet)
    ids, calls = [c["episode_id"] for c in driven["cases"]], []
    pretend(calls, broken={ids[1]}, faults={ids[2]})
    first = run_suite.run(driven, "constant_velocity", seeds=2, runs=str(tmp_path))
    expect(not first["complete"] and first["missing"] == {"simulation_failed": 2} and len(calls) == 10, f"{first['missing']}")
    expect(len({seed for _, seed in calls}) == 10, "a case gets the same random numbers again")
    calls.clear()
    pretend(calls)
    second = run_suite.run(driven, "constant_velocity", seeds=2, runs=str(tmp_path))
    expect(sorted(e for e, _ in calls) == [ids[1]] * 2, f"{calls}")
    rows = {_identity(r): r for r in second["rows"]}
    expect(second["complete"] and len(rows) == 10 == len(second["rows"]), "missing or doubled")
    ends = {k[0].split(":")[0]: r["outcome"] for k, r in rows.items() if k[1] == 1}
    expect(ends == {"lead-01": "clean", "braking-02": "collision", "standing-03": "policy-fault", "crossing-04": "collision",
                    "bend-05": "off-road"}, f"{ends}")
    expect(second["policy_faults"] == {"plan_failed": 2} and second["summary"]["failed"] == 0.8, f"{second['summary']}")
    stored = pq.read_table(os.path.join(second["folder"], "cases.parquet"))
    expect(stored.column_names == list(run_suite.columns("closed_loop_tracks")) and stored.to_pylist() == second["rows"], "the table")
    expect(not any(str(kind) == "null" for kind in stored.schema.types), "a column without a type")


def test_a_few_drives_without_an_end_are_repeated_at_once(driven, tmp_path, pretend, monkeypatch, capsys):
    """Nobody has to start a run again in the morning because one drive went wrong in the night."""
    import run_suite

    monkeypatch.setattr(run_suite, "A_FEW", 0.4)                # two of the five cases
    ids, calls = [c["episode_id"] for c in driven["cases"]], []

    def run(policy, name, broken=(), why="simulation_failed", **more):
        calls.clear()
        pretend(calls, broken=broken, why=why)
        done = run_suite.run(driven, policy, runs=str(tmp_path / name), **more)
        return done, [ids.index(key) for key, _ in calls]

    done, asked = run("constant_velocity", "once", {ids[1]: 1, ids[3]: 1})
    expect(done["complete"] and done["scored"] == 5 and asked == [0, 1, 2, 3, 4, 1, 3], f"{asked} {done['missing']}")
    # What fails again may be the policy's doing, unless the recorded driver does not get through either
    done, asked = run("constant_velocity", "again", {ids[1]})
    expect(not done["complete"] and done["missing"] == {"simulation_failed": 1} and not done["undrivable"] and asked == [0, 1, 2, 3, 4, 1], f"{asked} {done['missing']}")
    done, asked = run("replay_human", "again", {ids[1]})
    row = done["rows"][1]
    expect(done["complete"] and (done["undrivable"], done["scored"], done["missing"]) == (1, 4, {}) and asked == [0, 1, 2, 3, 4, 1], f"{asked} {done['missing']}")
    expect((row["reason"], row["detail"], row["failed"], row["score"]) == ("undrivable", "ValueError: it turns", None, None), f"{row}")
    expect(done["summary"]["cases"] == 4 and done["classes"][0]["cases"] == 4, "it counts")
    done, asked = run("replay_human", "again")
    expect(done["complete"] and done["undrivable"] == 1 and not asked, "it is over")
    done, _ = run("replay_human", "unreadable", {ids[1]}, why="load_failed")
    expect(not done["complete"] and done["missing"] == {"load_failed": 1} and not done["undrivable"], "a file that could not be read says nothing about the simulator")
    # With many of them, something else is wrong. They are repeated next time, and none is given up
    done, asked = run("replay_human", "many", ids[:3])
    expect(not done["complete"] and done["missing"] == {"simulation_failed": 3} and not done["undrivable"] and asked == [0, 1, 2, 3, 4], f"{asked} {done['missing']}")
    done, asked = run("replay_human", "many")
    expect(done["complete"] and done["scored"] == 5 and asked == [0, 1, 2], f"{asked}")
    # Nobody else is asked to drive what the recorded driver could not
    done, asked = run("constant_velocity", "others", undrivable={ids[1]: "why", "another": "of another suite"}, seeds=1)
    expect(done["complete"] and asked == [0, 2, 3, 4] and [r["detail"] for r in done["rows"] if r["reason"] == "undrivable"] == ["why"], f"{asked}")
    expect(pq.read_table(os.path.join(done["folder"], "cases.parquet")).to_pylist() == done["rows"], "the table")
    capsys.readouterr()
    run_suite.report([done])
    expect("5 cases, 1 x the simulator cannot finish the drive, not even with the recorded driver; complete" in capsys.readouterr().out, "it is not said")


def test_a_large_suite_is_driven_in_batches(driven, tmp_path, pretend, monkeypatch, capsys):
    import closed_loop
    import run_suite

    pretend()
    batches, drives, results = [], closed_loop.drives, []
    monkeypatch.setattr(closed_loop, "drives", lambda adapter, cases, **how: batches.append(len(cases)) or drives(adapter, cases, **how))
    for name, at_once in (("whole", 5), ("parts", 2)):
        monkeypatch.setattr(run_suite, "SCENES_AT_ONCE", at_once)
        done = run_suite.run(driven, "constant_velocity", runs=str(tmp_path / name))
        expect(done["complete"] and ("cases 3 to 4\n" in capsys.readouterr().out) == (name == "parts"), f"{done['missing']}")
        results.append([{k: v for k, v in row.items() if k != "finished_at"} for row in done["rows"]])
    expect(batches == [5, 2, 2, 1] and results[0] == results[1] and len(results[0]) == 5, f"{batches}")


def test_the_command_says_what_came_out(suite, tmp_path, capsys, monkeypatch):
    import run_suite
    import suites

    file = suites.save(suite, str(tmp_path / "suites"))
    with pytest.raises(SystemExit) as end:
        run_suite.main(["--suite", file, "--policy", "replay_human,stationary", "--runs", str(tmp_path / "runs")])
    said = capsys.readouterr().out
    expect(end.value.code == 0 and re.search(r"^ +drives +replay_human +stationary\n  all +5\* +0% 1\.000 +0% 0\.6\d\d$", said, re.M), said)
    expect(re.search(r"^  by situation\n    bend +1\* +0% 1\.000 +0% 0\.6\d\d$", said, re.M), said)
    with pytest.raises(SystemExit) as end:
        run_suite.main(["--suite", file, "--policy", "replay_human,vavam", "--runs", str(tmp_path / "runs")])
    expect("vavam cannot run on five" in str(end.value.code) and "replay_human: 15 cases; complete" in capsys.readouterr().out, f"{end.value.code}")
    monkeypatch.setenv("ALPASIM_PYTHON", str(tmp_path / "nowhere"))
    with pytest.raises(SystemExit) as end:
        run_suite.main(["--suite", "synthetic-closed", "--policy", "stationary", "--runs", str(tmp_path / "runs")])
    expect("has no AlpaSim" in str(end.value.code), f"{end.value.code}")


def test_the_packages_that_the_readme_names_are_enough(suite, tmp_path):
    """What else the tests install is hidden from the command, and from the policy server that it starts."""
    import suites

    readme = (LAKEHOUSE / "evaluation/README.md").read_text(encoding="utf-8")
    named = {"pytest", "protobuf", *re.search(r"^pip install ([a-z -]+?) +#", readme, re.M).group(1).split()}
    modules = {"opencv-python-headless": "cv2", "pillow": "PIL"}
    installed = re.findall(r"^[A-Za-z0-9-]+", (LAKEHOUSE / "tests/requirements.txt").read_text(encoding="utf-8"), re.M)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    for name in {*installed} - named:
        (hidden / f"{modules.get(name, name.replace('-', '_'))}.py").write_text("raise ModuleNotFoundError(__name__)\n")
    expect({"cv2.py", "pandas.py", "scipy.py"} <= set(os.listdir(hidden)), f"{os.listdir(hidden)}")
    done = subprocess.run(
        [sys.executable, "run_suite.py", "--suite", suites.save(suite, str(tmp_path)), "--policy", "route_idm", "--runs", str(tmp_path / "runs")],
        cwd=LAKEHOUSE / "evaluation", env={**os.environ, "PYTHONPATH": str(hidden)}, capture_output=True, text=True)
    expect(done.returncode == 0 and "route_idm: 15 cases; complete" in done.stdout, done.stdout[-1500:] + done.stderr[-1500:])


def apart_at_the_end(drawing, end):
    """How far the front of the candidate is from the edge of the road user that it hits, when it does, in a drawing of the
    scorecard. For a policy that drives straight on, which is up the page: there y is negative."""
    k, other = drawing["times"].index(end["after_s"]), drawing["others"][end["partner"]]
    x, y, _ = drawing["candidate"][k]
    front = y - (drawing["center"] + drawing["size"][0] / 2)
    return math.hypot(max(0, abs(other["at"][k][0] - x) - drawing["size"][1] / 2), max(0, front - other["at"][k][1])) - math.hypot(*other["size"]) / 2


@pytest.mark.skipif("ALPASIM_PYTHON" not in os.environ, reason="ALPASIM_PYTHON does not name a Python with AlpaSim")
def test_a_suite_is_driven_in_alpasim(driven, tmp_path, monkeypatch):
    import gate
    import run_suite
    import scorecard
    from synthetic import SyntheticAdapter

    monkeypatch.setattr(run_suite, "SCENES_AT_ONCE", 3)
    done = run_suite.run(driven, "constant_velocity", runs=str(tmp_path))
    expect(done["complete"] and done["summary"]["outcomes"] == {"collision": 3, "off-road": 1, "clean": 1}, f"{done['summary']}")
    answers = done["checks"]["policy"]["answers"]
    expect(answers["speed"] == "passed" and {*answers.values()} == {"passed", "does not apply"}, f"the server that AlpaSim asks has not been checked: {answers}")
    expect(done["simulator_version"].startswith("alpasim_runtime ") and done["rows"][0]["simulator_version"] == done["simulator_version"], "version")
    expect(all(os.path.exists(os.path.join(done["folder"], r[k])) for r in done["rows"] for k in ("drive", "log")), "the logs are elsewhere")
    # The scorecard can draw them. For all other tests, the drives are made up
    sides, hit = scorecard.WHO["gate"], 0
    rows = dict.fromkeys(sides, run_suite.rows_of(done["folder"]))
    for scene in gate.scenes(driven, done["rows"], done["rows"], "failed"):
        for who in sides:
            scene[who]["run"] = done["run_id"]
        scene = scorecard._with_drawing(scene, driven, SyntheticAdapter(), str(tmp_path), rows)
        expect("drawing" in scene and scene["drawing"]["others"], f"{scene['clip_id']}: {scene.get('no_drawing')}")
        if scene["candidate"]["partner"]:
            hit, apart = hit + 1, apart_at_the_end(scene["drawing"], scene["candidate"])
            expect(-3 < apart <= 0.05, f"{scene['clip_id']}: {scene['candidate']['partner']} is {apart:.2f} m away when it is hit")
    expect(hit == 3, f"{hit} of 3 collisions are drawn")
