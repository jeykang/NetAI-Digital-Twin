"""Nothing is scored before dataset and policy have passed the input check, and what it found stays with the scores."""
import dataclasses
import json
import math
import os

import pytest

from .contracts import expect

pytest.importorskip("grpc")
pytest.importorskip("numpy")
pytest.importorskip("yaml")
pytest.importorskip("pyarrow")
from .test_gate import TERMS  # noqa: E402
from .test_run_suite import CLIPS, driven, fake_drives, pretend, suite  # noqa: E402,F401  (fixtures)

replace = dataclasses.replace


@pytest.fixture
def own(monkeypatch, tmp_path):
    """Results of this test alone, in the folder of the runs. The other tests share theirs."""
    monkeypatch.delenv("EVAL_CHECKS")
    return tmp_path / "runs"


def _results(runs):
    """{name of a result without its hash: how many there are}"""
    names = [name.rsplit("--", 1)[0] for name in os.listdir(runs / "checks")] if (runs / "checks").exists() else []
    return {name: names.count(name) for name in names}


def _found(**answers):
    from findings import finding
    from synthetic import CAR

    return {"clips": [], "car": CAR[2], "findings": [finding(check.replace("_", " "), answer, "because") for check, answer in answers.items()]}


# ── the results ──────────────────────────────────────────────────────────────────────────


def test_the_command_checks_both_sides_and_keeps_the_answers(evaluation, own, capsys, monkeypatch):
    pytest.importorskip("cv2")
    import check_dataset
    import check_inputs
    import check_policy

    command = ["--dataset", "synthetic", "--policy", "route_idm,image_follower", "--runs", str(own)]

    def answer(*more):
        with pytest.raises(SystemExit) as end:
            check_inputs.main([*command, *more])
        return end.value.code, capsys.readouterr().out

    code, said = answer()
    expect(code == 0 and said.count("[check]") == 3 and said.count("\n  passed; ") == 3, said)
    expect("synthetic (dataset)" in said and "camera camera_front" in said and "note: could not tell: slope, standing, classes" in said, said)
    expect("route_idm (policy)" in said and "input tracks" in said and " plans, " in said and " s at most; most memory: RAM " in said, said)
    results = {"dataset--synthetic": 1, "policy--route_idm": 1, "policy--image_follower": 1}
    expect(_results(own) == results, f"{_results(own)}")
    for module in (check_dataset, check_policy):
        monkeypatch.setattr(module, "check", lambda *a, **k: pytest.fail("it is done again"))
    code, again = answer()
    expect(code == 0 and again == "\n".join(line for line in said.split("\n") if not line.startswith("[check]")), again)
    monkeypatch.setattr(check_dataset, "check", lambda *a, **k: _found(speed="failed", origin="not measured"))
    monkeypatch.setattr(check_policy, "check", lambda *a, **k: _found(speed="passed"))
    code, said = answer("--again")
    expect(code == 1 and said.count("\n  NOT PASSED; ") == 1 and said.count("\n  passed; ") == 2 and _results(own) == results, said)


def test_the_command_refuses_what_it_cannot_do(evaluation, own, capsys, monkeypatch):
    import check_inputs
    import registry

    for more, why in ((["--policy", "vavam"], "vavam cannot run on synthetic: it knows photographs"), (["--policy", "nobody"], "nobody"),
                      (["--policy", "route_idm,stationary", "--policy-at", "localhost:1"], "are about one policy")):
        with pytest.raises(SystemExit) as end:
            check_inputs.main(["--dataset", "synthetic", "--clips", "bend-05,lead-01", "--runs", str(own), *more])
        expect(why in str(end.value.code), f"{more}: {end.value.code}")
    sheet = registry.dataset("synthetic")
    monkeypatch.setattr(registry, "dataset", lambda name: {**sheet, "name": name})
    with pytest.raises(SystemExit) as end:
        check_inputs.main(["--dataset", "mine", "--runs", str(own)])
    expect("mine has a sheet, but no adapter" in str(end.value.code), f"{end.value.code}")


def test_what_can_change_an_answer_makes_another_result(evaluation, own, monkeypatch):
    import check_dataset
    import check_inputs
    import check_policy
    import provenance
    import registry
    from synthetic import SyntheticAdapter

    class Mine(SyntheticAdapter):
        pass

    asked = []
    monkeypatch.setattr(check_dataset, "check", lambda *a, **k: asked.append(1) or _found(speed="passed"))
    monkeypatch.setattr(check_policy, "check", lambda *a, **k: asked.append(1) or _found(speed="passed"))
    data, sheet = registry.dataset("synthetic"), registry.policy("route_idm")
    about, hashes = {"machine": "here", "code_sha256": "1", "weights": {"sha256": "2"}}, {clip: "1" for clip in CLIPS}

    def dataset(adapter=SyntheticAdapter(), sheet=data, clips=hashes, **more):
        return check_inputs.dataset(adapter, sheet, runs=str(own), clips=clips, **more)["folder"]

    def policy(sheet=sheet, asked={"horizon_s": 4.0, "step_s": 0.5}, about=about, data=data, car="car"):  # noqa: B006
        return check_inputs.policy(None, sheet, asked, about, check_policy.cameras_of(sheet, data), car, runs=str(own))["folder"]

    def seen(**other):
        """The dataset with another camera, and no description of it but its sheet."""
        return {**data, "camera_set": None, "cameras": {"camera_front": {**data["cameras"]["camera_front"], **other}}}

    seeing = {**sheet, "needs": {**registry.policy("image_follower")["needs"], "camera_set": None}}
    folders = {
        "a dataset": dataset(), "another clip": dataset(clips={**hashes, "lead-02": "1"}), "another content": dataset(clips={**hashes, "lead-01": "2"}),
        "no content": dataset(clips=CLIPS), "all clips": dataset(clips=None), "fewer clips": dataset(n=2), "no sensors": dataset(sensors=[]),
        "a camera": dataset(sensors=["camera_front"]), "another adapter": dataset(Mine()), "a waiver": dataset(sheet={**data, "waived": {"slope": "it is flat"}}),
        "another sheet": dataset(sheet={**data, "route": False}),
        "a policy": policy(), "another need": policy({**sheet, "needs": {**sheet["needs"], "route": False}}), "a longer plan": policy(asked={"horizon_s": 6.4, "step_s": 0.5}),
        "numbers": policy({**sheet, "seeded": True}), "a network": policy({**sheet, "trained_on": ["roads"]}), "waived": policy({**sheet, "waived": {"axes": "why"}}),
        "other weights": policy(about={**about, "weights": {"sha256": "3"}}), "another machine": policy(about={**about, "machine": "there"}),
        "other code there": policy(about={**about, "code_sha256": "2"}), "another word for a car": policy(car="automobile"),
        "a policy that sees": policy(seeing), "another camera": policy(seeing, data=seen()), "a smaller one": policy(seeing, data=seen(width=320)),
        "a slower one": policy(seeing, data=seen(hz=5)), "its own camera": policy({**sheet, "needs": registry.policy("image_follower_nuplan")["needs"]})}
    expect(len(set(folders.values())) == len(folders) == len(asked), f"{len(asked)} of {len(folders)}: {folders}")
    same = [dataset(), dataset(clips=dict(reversed(hashes.items()))), dataset(sheet={**data, "title": "other", "notes": "words", "licence": {}}),
            dataset(sheet={**data, "waived": {}}), policy(), policy({**sheet, "title": "other", "sources": ["a page"]}), policy(data={**data, "hz": 1})]
    expect(set(same) == {folders["a dataset"], folders["a policy"]} and len(asked) == len(folders), f"{same}")
    for change in (lambda m: m.setattr(provenance, "code", lambda: {"code_sha": None, "code_sha256": "0"}),
                   lambda m: m.setattr(check_inputs, "ASKS", {"dataset": ("findings.py",), "policy": ("findings.py",)})):
        with monkeypatch.context() as m:
            change(m)
            expect(not {dataset(), policy()} & set(folders.values()), "other code gives other answers")
    examples = own / "examples"
    monkeypatch.setattr(check_policy, "SAMPLES", str(examples))
    expect(policy() == folders["a policy"], "there are none in either place")
    (examples / "route_idm").mkdir(parents=True)
    (examples / "route_idm" / "sample.json").write_text("{}")
    expect(policy() not in folders.values(), "examples of its authors are a part of the check")


def test_a_change_in_the_adapter_makes_another_result(evaluation, own, tmp_path, monkeypatch):
    """Also one in the class that it is derived from, wherever that is."""
    import importlib

    import check_dataset
    import check_inputs
    import registry

    name = f"adapter_{tmp_path.name.replace('-', '_')}"                 # one that no other test imports
    base, derived = tmp_path / f"{name}_base.py", tmp_path / f"{name}.py"
    base.write_text("from synthetic import SyntheticAdapter\n\n\nclass Base(SyntheticAdapter):\n    pass\n")
    derived.write_text(f"from {name}_base import Base\n\n\nclass Derived(Base):\n    pass\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    adapter = importlib.import_module(name).Derived()
    monkeypatch.setattr(check_dataset, "check", lambda *a, **k: _found(speed="passed"))
    folders = []
    for changed in (derived, base, None):
        folders.append(check_inputs.dataset(adapter, registry.dataset("synthetic"), runs=str(own))["folder"])
        if changed:
            changed.write_text(changed.read_text() + "# changed\n")
    expect(len(set(folders)) == 3, f"{folders}")


def test_a_failure_is_looked_at_again_until_it_is_gone(evaluation, own, monkeypatch):
    """Its cause may be outside of what the hash covers, such as a file of the dataset or a package. What has passed is kept."""
    import check_dataset
    import check_inputs
    import registry
    from synthetic import SyntheticAdapter

    answers = [_found(speed="failed"), _found(speed="failed"), _found(speed="passed"), _found(speed="failed"), _found(speed="failed")]
    monkeypatch.setattr(check_dataset, "check", lambda *a, **k: answers.pop(0))

    def result(**sheet):
        return check_inputs.dataset(SyntheticAdapter(), {**registry.dataset("synthetic"), **sheet}, runs=str(own))["findings"][0]["answer"]

    expect([result() for _ in range(5)] == ["failed", "failed", "passed", "passed", "passed"] and len(answers) == 2, f"{answers}")
    waived = {"waived": {"speed": "they give none"}}
    expect([result(**waived) for _ in range(3)] == ["failed"] * 3 and len(answers) == 1, "what is waived fails for good")


def test_what_is_waived_is_told_and_nothing_else_is(evaluation):
    import check_inputs

    waived = {"input camera_rear": "it is only there", "slope": "it is flat", "origin": "they do not say", "nothing": "a word too many"}
    found = _found(input_camera_rear="failed", speed="failed", slope="passed", origin="not measured", moment="not measured")
    found["findings"][0]["check"] = "input camera_rear 0.3 s back"
    problems, remarks = check_inputs.judged(found, {"waived": waived})
    expect(problems == ["speed: because"], f"{problems}")
    expect(remarks == ["'input camera_rear' fails and is waived: it is only there", "'slope' is waived and does not fail any more",
                       "'origin' is waived and does not fail any more", "could not tell: origin, moment"], f"{remarks}")
    with pytest.raises(check_inputs.CheckError, match="(?s)late has not passed.*  speed: because\nRepair the code that hands its input over.*check.json"):
        check_inputs.insist({**found, "kind": "policy", "name": "late", "made_at": "", "folder": "/runs/checks/policy--late--1"}, {"waived": waived})


# ── what a run makes of them ─────────────────────────────────────────────────────────────


def test_a_run_keeps_what_the_check_found(suite, own):  # noqa: F811
    """Only the sensors that a policy uses are looked at, so that one that is broken stops nobody else."""
    pytest.importorskip("cv2")
    import run_suite

    answers = {}
    for policy in ("route_idm", "image_follower"):
        done = run_suite.run(suite, policy, runs=str(own))
        with open(os.path.join(done["folder"], "run.json")) as fh:
            expect(json.load(fh)["checks"] == done["checks"], "the report is not what is stored")
        answers[policy] = {kind: check["answers"] for kind, check in done["checks"].items()}
        for kind, check in done["checks"].items():
            expect(os.path.exists(own / "checks" / check["check"] / "check.json") and "failed" not in check["answers"].values(), f"{check}")
        expect(done["checks"]["policy"]["measured"]["plans"] > 10 and "measured" not in done["checks"]["dataset"], f"{done['checks']}")
        remark, = done["checks"]["dataset"]["remarks"]
        expect(remark.startswith("input check of the dataset: could not tell: ") and "slope" in remark and not done["remarks"], f"{done['remarks']} {remark}")
    expect(answers["route_idm"]["dataset"]["cameras"] == "does not apply" and answers["image_follower"]["dataset"]["camera camera_front"] == "passed", f"{answers}")
    expect(answers["route_idm"]["policy"]["tracks"] == "passed" and answers["image_follower"]["policy"]["tracks"] == "does not apply", f"{answers}")
    expect(_results(own) == {"dataset--synthetic": 2, "policy--route_idm": 1, "policy--image_follower": 1}, f"{_results(own)}")


def _turned(sc):
    """Velocity as if it had been recorded in the vehicle's frame."""
    out = []
    for e in sc.ego:
        c, s = math.cos(e.yaw), math.sin(e.yaw)
        out.append(replace(e, vx=c * e.vx + s * e.vy, vy=c * e.vy - s * e.vx))
    return replace(sc, ego=out)


@pytest.fixture
def adapter(evaluation, monkeypatch):
    """adapter(change of a clip): the synthetic dataset, read by an adapter that makes a mistake."""
    import run_suite
    from synthetic import SyntheticAdapter

    def make(change):
        class Changed(SyntheticAdapter):
            def load(self, clip_id):
                sc = super().load(clip_id)
                return None if sc is None else change(sc)

        monkeypatch.setattr(run_suite, "get_adapter", lambda name: Changed())
        return Changed()
    return make


def test_a_dataset_that_does_not_pass_is_not_scored(own, adapter):
    import check_inputs
    import run_suite
    import suites

    wrong = suites.build(adapter(_turned), "turned", "open_loop", CLIPS)
    with pytest.raises(check_inputs.CheckError) as end:
        run_suite.run(wrong, "constant_velocity", runs=str(own))
    said = str(end.value)
    expect("synthetic has not passed the input check, so nothing is scored" in said and "speed: " in said and "if it were given in the vehicle's frame" in said, said)
    expect("Repair its adapter" in said and said.endswith("check.json") and os.path.exists(said.rsplit(": ", 1)[1]), said)
    expect(os.listdir(own) == ["checks"], f"something ran: {os.listdir(own)}")
    done = run_suite.run(suites.build(adapter(lambda sc: sc), "turned", "open_loop", CLIPS), "constant_velocity", runs=str(own))
    expect(done["complete"], "and once it is repaired, it runs")


LATE = """
import dataclasses, math, policies

class Late(policies.RouteIDM):
    name = "late"

    def plan(self, obs):
        now, then = obs.ego_state, obs.ego_history[0]
        speed = math.hypot(then.vx, then.vy)
        now = dataclasses.replace(now, vx=speed * math.cos(now.yaw), vy=speed * math.sin(now.yaw))
        return super().plan(dataclasses.replace(obs, ego_history=[*obs.ego_history[:-1], now]))

class Broken(Late):
    def plan(self, obs):
        return self.weights(obs)
"""


def test_a_policy_that_does_not_pass_is_not_scored(suite, own, tmp_path, monkeypatch):  # noqa: F811
    """It takes the speed of two seconds ago for the one of now, as two experiments did in June. It is asked in its own
    process, through the same server as in a run."""
    import registry
    import run_suite

    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "late_policy.py").write_text(LATE)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "code"))
    sheet = {**registry.policy("route_idm"), "name": "late", "code": "late_policy:Late"}
    monkeypatch.setattr(registry, "policy", lambda name: sheet)
    with pytest.raises(RuntimeError) as end:
        run_suite.run(suite, "late", runs=str(own))
    said = str(end.value)
    expect("late has not passed the input check" in said and "speed: " in said and "if it were the one of two seconds before" in said, said)
    expect(os.listdir(own) == ["checks"] and _results(own) == {"dataset--synthetic": 1, "policy--late": 1}, f"something ran: {os.listdir(own)}")
    log = own / "checks" / said.split("/checks/")[1].split("/")[0] / "policy.log"
    expect(said.endswith(f"What it said itself: {log}") and "late answers at" in log.read_text(), f"{said}")
    sheet["code"] = "late_policy:Broken"
    with pytest.raises(RuntimeError, match="plans: no usable plan on an empty road: AttributeError: 'Broken' object has no attribute 'weights'") as end:
        run_suite.run(suite, "late", runs=str(own))
    trace = open(str(end.value).rsplit("What it said itself: ", 1)[1]).read()
    expect("Traceback" in trace and "return self.weights(obs)" in trace, f"nobody finds the line: {trace}")
    sheet["code"] = "late_policy:Late"
    sheet["waived"] = {"speed": "it is only here to be late"}
    done = run_suite.run(suite, "late", runs=str(own))
    expect(done["complete"] and done["remarks"] == ["input check: 'speed' fails and is waived: it is only here to be late"], f"{done['remarks']}")


def test_a_waiver_is_told_with_every_score(own, adapter, monkeypatch, capsys):
    import registry
    import run_suite
    import suites

    flat = suites.build(adapter(lambda sc: replace(sc, ego=[replace(e, qx=0.0, qy=0.0, qz=0.0, qw=1.0) for e in sc.ego])), "flat", "open_loop", CLIPS)
    with pytest.raises(RuntimeError, match="attitude: qx, qy, qz and qw are left at their defaults"):
        run_suite.run(flat, "stationary", runs=str(own))
    sheet, why = registry.dataset("synthetic"), "'attitude' fails and is waived: nobody here reads it"
    monkeypatch.setattr(registry, "dataset", lambda name: {**sheet, "waived": {"attitude": "nobody here reads it"}})
    done = run_suite.run(flat, "stationary", runs=str(own))
    expect(done["complete"] and f"input check of the dataset: {why}" in done["checks"]["dataset"]["remarks"], f"{done['checks']}")
    run_suite.report([done])
    expect(f"note: input check of the dataset: {why}" in capsys.readouterr().out, "nobody is told")


def test_a_verdict_says_what_the_check_could_not_tell(driven, own, pretend, tmp_path):  # noqa: F811
    import gate
    import suites
    import yaml

    pretend()
    (tmp_path / "mine.yaml").write_text(yaml.safe_dump({**TERMS, "suite": suites.save(driven, str(tmp_path)), "baseline": "replay_human",
                                                        "candidate": "constant_velocity", "measure": "failed", "screen": None}))
    done = gate.decide(gate.load(str(tmp_path / "mine.yaml")), runs=str(own), say=lambda text: None)
    told = [r for r in done["remarks"] if "input check" in r]
    expect(len(told) == 1 and told[0].startswith("input check of the dataset: could not tell: "), f"once, although three runs have asked: {done['remarks']}")


def test_a_gate_gives_no_verdict_when_a_side_does_not_pass(own, adapter, tmp_path, monkeypatch, pretend, capsys):  # noqa: F811
    import gate
    import suites
    import yaml

    pretend()
    wrong = suites.build(adapter(_turned), "turned", "closed_loop_tracks", CLIPS)
    (tmp_path / "mine.yaml").write_text(yaml.safe_dump({**TERMS, "suite": suites.save(wrong, str(tmp_path)), "screen": None}))
    with pytest.raises(SystemExit) as end:
        gate.main([str(tmp_path / "mine.yaml"), "--runs", str(own)])
    expect(end.value.code == 2 and "has not passed the input check" in capsys.readouterr().err, f"{end.value.code}")
    expect(not (own / "gates" / "mine" / "verdict.json").exists(), "there is a verdict")


def test_a_server_that_is_gone_is_no_failure_of_the_policy(evaluation, own):
    import check_inputs
    import policies
    import registry

    class Gone:
        def plan(self, obs):
            raise policies.NoPlan("the server is gone")

    with pytest.raises(check_inputs.CheckError, match="the input check of route_idm came to no end: the server is gone"):
        check_inputs.policy(Gone(), registry.policy("route_idm"), {"horizon_s": 4.0, "step_s": 0.5}, {}, {}, None, runs=str(own))
    folder, = (own / "checks").iterdir()
    expect(not list(folder.iterdir()), "half a check looks like a whole one")
