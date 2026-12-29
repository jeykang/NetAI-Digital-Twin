"""What a policy fails in is there to be trained on. So nothing of it comes from a suite that judges policies."""
import json
import os
import random
import re
import shlex

import pytest

from .contracts import LAKEHOUSE, expect
from .test_manifests import Drives, judged, of_drive, trained, why  # noqa: F401  one is a fixture
from .test_run_suite import pretend  # noqa: F401  a fixture
from .test_scorecard import _ends, _suite
from .test_suites import _Drives, _release, adapter, folders  # noqa: F401  fixtures, too

pytest.importorskip("grpc")
pytest.importorskip("numpy")
yaml = pytest.importorskip("yaml")
pq = pytest.importorskip("pyarrow.parquet")

FIVE = ["lead-01", "braking-02", "standing-03", "crossing-04", "bend-04"]      # none of them is kept back for later suites


def searched(data, name, clips, level="closed_loop_tracks", **how):
    """A discovery suite of these clips, stored."""
    import suites

    suite = suites.build(data, name, level, clips, discovery=True, **how)
    suites.save(suite)
    return suite


def with_failures(release, clips, policy="vavam", at_us=12_300_000):
    """The same release, if nothing but the failure of a policy had brought these clips into Gold."""
    import suites

    clips = [{**clip, "gold": True, "why": "failure", "failed_by": {policy: at_us}} if clip["clip_id"] in clips else clip for clip in release["clips"]]
    release = {**release, "clips": clips}
    return {**release, "sha256": suites._hash(release)}


# ── which clips are for what ─────────────────────────────────────────────────────────────

def test_a_drive_is_for_finding_failures_or_for_judging(adapter, folders, monkeypatch, capsys):  # noqa: F811
    """Whichever suite comes first, without being told, and with all of its clips, also those that are in no suite."""
    import adapters
    import suites

    drives = Drives(adapter)                    # with four clips each
    monkeypatch.setitem(adapters.ADAPTERS, "synthetic", lambda: drives)

    def build(name, *how):
        suites.main(["build", name, "--dataset", "synthetic", "--level", "closed_loop_tracks", "--clips", "all", *how])
        suite = suites.load(name)
        return suite, {clip["drive"] for clip in suite["clips"].values()}, capsys.readouterr().out

    judged(drives, "gate", ["lead-02", "standing-12"])
    everything = {of_drive(clip) for clip in drives.list_clips()}
    back = {drive for drive in everything if suites.kept_back(drive, 0.2)}
    expect(len(everything) == 15 and len(back) == 3 and back.isdisjoint({"lead, drive 0", "standing, drive 2"}), f"test setup: {back}")
    found, searched_in, said = build("found", "--discovery", "--draw", "9")
    expect(len(searched_in) == 9 and searched_in < everything - back - {"lead, drive 0", "standing, drive 2"}, f"{searched_in}")
    expect("9 drawn from 60 listed clips, 52 of them from other drives than gate, 40 of these not kept back for later suites" in said
           and "for finding failures (failures.py), not for judging policies" in said and found["purpose"] == "discovery", said)
    expect(build("found", "--discovery", "--draw", "9")[0] == found, "the same command makes another suite")
    elsewhere = {**found, "name": "elsewhere", "dataset": "another one"}
    suites.save({**elsewhere, "sha256": suites._hash(elsewhere)})       # is nothing to this dataset
    fresh, judged_in, said = build("fresh")
    expect(judged_in == everything - searched_in and "24 of them from other drives than found" in said, f"{judged_in}\n{said}")
    expect("purpose" not in fresh and "finding failures" not in said, said)
    with pytest.raises(SystemExit, match="no clip is left for more: all 60 listed clips, 0 of them from other drives than found, fresh, gate, 0 of these"):
        build("more", "--discovery")
    # what is kept back is not there for a search, even if nothing else is
    with pytest.raises(suites.SuiteError, match="no clip is left for more: all 1 listed clips, 0 of these not kept back for later suites"):
        suites.build(adapter, "more", "closed_loop_tracks", ["lead-04"], discovery=True)


def test_what_a_search_has_seen_may_be_trained_on(adapter, folders, capsys):  # noqa: F811
    """No suite has to be given up for it."""
    import manifests
    import suites

    judged(adapter, "gate", ["lead-01"])
    found = searched(adapter, "found", ["lead-02", "braking-02", "lead-04"])
    expect(list(found["clips"]) == ["lead-02", "braking-02"], f"lead-04 is kept back: {list(found['clips'])}")
    manifest = manifests.build(adapter, "train", ["lead-01", "lead-02", "braking-02", "lead-03"])
    expect(list(manifest["clips"]) == ["lead-02", "braking-02", "lead-03"] and why(manifest) == {"lead-01": ("suite", "gate")}, f"{manifest}")
    expect((set(manifest["suites"]), manifest["given_up"]) == ({"gate"}, {}), f"{manifest['suites']}, {manifest['given_up']}")
    suites.save(manifest)
    manifests.apart(adapter, manifest)
    manifests.main(["check"])
    said = capsys.readouterr().out
    expect(said.endswith("  shares no drive with a suite that judges policies\n"), said)
    # what is handed out for training is no place to look for failures any more
    with pytest.raises(suites.SuiteError, match="no clip is left for next"):
        searched(adapter, "next", ["lead-02", "lead-03"], without=suites.set_apart("synthetic", "next", discovery=True))
    # whoever gives it up all the same does no harm
    expect(manifests.build(adapter, "other", ["lead-02"], give_up=["found"])["given_up"] == {"found": found["sha256"]}, "it cannot be given up")


def test_no_verdict_rests_on_a_suite_for_finding_failures(adapter, folders):  # noqa: F811
    import compare_suites
    import gate

    judged(adapter, "judges", ["lead-01", "braking-01"])
    searched(adapter, "found", ["lead-02", "braking-02"])
    searched(adapter, "plans", ["lead-03"], level="open_loop")
    path = folders / "mine.yaml"

    def ask(program, **terms):
        of = {"baseline": "constant_velocity", "candidate": "route_idm", "margin": {"failed": 0.1, "score": 0.05}} if program is gate else {
            "policy": "route_idm", "margin": 0.1}
        path.write_text(yaml.safe_dump({"name": "mine", **of, **terms}))
        return program.load(str(path))

    for program, terms, which in ((gate, {"suite": "found"}, "found"), (gate, {"suite": "judges", "screen": "plans"}, "plans"),
                                  (compare_suites, {"suite": "found", "control": "judges"}, "found"),
                                  (compare_suites, {"suite": "judges", "control": "found"}, "found")):
        with pytest.raises(gate.registered.TermsError, match=f"mine.yaml: {which} is for finding failures, .* No verdict can rest on it"):
            ask(program, **terms)
    expect(ask(gate, suite="judges")["name"] == "mine", "test setup: nothing else is wrong with the question")


def test_no_policy_is_judged_in_a_clip_because_another_one_failed_there(adapter, folders):  # noqa: F811
    """It would fail there again, and one that is just as good need not. For training the clip is in Gold, and in it for that reason."""
    import manifests
    import suites

    hard, easy = {"lead-01": None, "braking-01": None}, {"lead-02": None, "bend-01": None, "bend-02": None}
    release = with_failures(_release(hard, easy), ["lead-02", "bend-02"])
    path = folders / "2027-02.json"
    path.write_text(json.dumps(release))
    expect(suites.load_release(str(path)) == release, "test setup")

    def built(clips, **how):
        suite = suites.build(data, "mine", "closed_loop_tracks", clips, release=release, **how)
        return {clip: about["situation"] for clip, about in suite["clips"].items()}, suite["chosen"]

    data = _Drives(adapter)             # as in most datasets, nothing but the release says what kind of clip it is
    data.drives_known = False
    expect(built("gold") == ({"braking-01": "traffic", "lead-01": "traffic"}, "all 2 clips in Gold (without the 2 that only a failure brought in)"), f"{built('gold')}")
    expect(built("control") == ({"bend-01": None, "bend-02": None, "lead-02": None}, "all 3 clips outside Gold (with the 2 that only a failure brought in)"),
           f"{built('control')}")
    everything = {"bend-01": None, "bend-02": None, "braking-01": "traffic", "lead-01": "traffic", "lead-02": None}
    expect(built("all") == (everything, "all 5 clips of the release") and built(list(everything))[0] == everything, f"{built('all')}")
    in_gold = {"bend-02": "failure", "braking-01": "traffic", "lead-01": "traffic", "lead-02": "failure"}
    expect(built("gold", discovery=True) == (in_gold, "all 4 clips in Gold, 4 of these not kept back for later suites"), f"{built('gold', discovery=True)}")
    expect(release == json.loads(path.read_text()), "the release has been changed")

    manifest = manifests.build(adapter, "train", "gold", release=release, reserve=0)
    about = manifest["clips"]["lead-02"]
    expect(list(manifest["clips"]) == list(in_gold) and manifest["chosen"] == "all 4 clips in Gold", f"{manifest}")
    expect((about["gold"], about["why"], about["failed_by"]) == (True, "failure", {"vavam": 12_300_000}) and "failed_by" not in manifest["clips"]["lead-01"],
           f"{manifest['clips']}")
    suites.save(manifest)
    expect(manifests.export(adapter, manifest, str(folders / "out")) == [], "all of them are there")
    stored = pq.read_table(folders / "out" / "train.parquet")
    expect({row["clip_id"]: row["failed_by"] and dict(row["failed_by"]) for row in stored.to_pylist()}
           == {"bend-02": {"vavam": 12_300_000}, "braking-01": None, "lead-01": None, "lead-02": {"vavam": 12_300_000}}, f"{stored.to_pylist()}")


# ── when a clip counts as failed ─────────────────────────────────────────────────────────

def test_a_clip_has_failed_if_half_of_its_seeds_have(evaluation):
    import failures

    suite = _suite({f"{drive}-1": {} for drive in "abcdefg"})
    rows = [{**row, "reason": None} for row in _ends(
        suite, {"a-1": {1, 3}, "b-1": {4}, "c-1": True, "d-1": None, "e-1": {1, 2, 4}, "g-1": True}, seeds=4)]
    for row in rows:                # of e the policy's own program ended two seeds, of g all of them
        if (row["clip_id"], row["seed"]) in {("e-1", 1), ("e-1", 2), *(("g-1", seed) for seed in range(1, 5))}:
            row["outcome"] = "policy-fault"
    clips = failures.by_clip(suite, rows, frozenset({"c-1:tracks:5000000"}))
    expect({clip: (case["failed"], case["share"]) for clip, case in clips.items()} == {
        "a-1": (True, 0.5), "b-1": (False, 0.25), "e-1": (True, 0.5), "f-1": (False, 0.0)}, f"{clips}")
    expect((clips["e-1"]["seed"], clips["e-1"]["outcome"], clips["e-1"]["partner"], clips["e-1"]["after_s"]) == (4, "collision", "car-7", 2.5), f"{clips['e-1']}")
    # in open loop the server says why there is no plan, and nobody drives
    planned = [{**row, "outcome": None, "reason": reason} for row, reason in zip(rows, ("no_plan", "short_plan", "bad_plan", "plan_failed"))]
    expect(failures.by_clip(suite, planned) == {}, "a policy without a plan has not failed because of the clip")


@pytest.fixture
def data(folders, tmp_path):  # noqa: F811
    """The synthetic dataset, with a folder for its signals."""
    from planning import signals

    return signals.open_dataset("synthetic", str(tmp_path / "data"))


def _signal(data, name):
    return pq.read_table(os.path.join(data.root, ".failures", f"{name}.parquet"))


def test_a_search_writes_down_where_and_when_a_policy_fails(data, pretend, tmp_path, capsys):  # noqa: F811
    import failures
    import run_suite

    pretend(calls := [])
    suite, runs = searched(data, "found", FIVE), str(tmp_path / "runs")
    out = failures.search(suite, ["constant_velocity", "route_idm"], data, runs=runs)
    said = capsys.readouterr().out
    expect([episode for episode, _ in calls] == 3 * [case["episode_id"] for case in suite["cases"]], f"the recorded driver and two policies: {calls}")
    expect(failures.ONLY_PLANS not in out["remarks"], f"in closed loop, somebody drives: {out['remarks']}")
    expect(out["failed"] == {"constant_velocity": 4, "route_idm": 0} and re.search(r"constant_velocity +fails in 4 of 5 clips: \d x ", said)
           and re.search(r"route_idm +fails in 0 of 5 clips\n", said) and "recorded driver   fails in 0 of 5 cases\n" in said, f"{out}\n{said}")
    table = _signal(data, "found--constant_velocity")
    expect(table.column_names == list(failures.COLUMNS) and not any(str(kind) == "null" for kind in table.schema.types), f"{table.schema}")
    folder = tmp_path / "runs" / out["runs"]["constant_velocity"]
    rows, driven = ({row["clip_id"]: row for row in of} for of in (table.to_pylist(), run_suite.rows_of(str(folder)).values()))
    expect(list(rows) == FIVE and {clip for clip, row in rows.items() if not row["failed"]} == {"lead-01"}, f"{rows}")
    of_run = {"policy": "constant_velocity", "suite": "found", "suite_sha256": suite["sha256"], "level": "closed_loop_tracks",
              "run_id": out["runs"]["constant_velocity"], "fingerprint": json.loads((folder / "run.json").read_text())["fingerprint"]}
    for case in suite["cases"]:
        row, end = rows[case["clip_id"]], driven[case["clip_id"]]
        expect({k: row[k] for k in of_run} == of_run, f"{row}")
        expect((row["episode_id"], row["start_us"], row["drive_id"]) == (case["episode_id"], case["takeover_us"], case["clip_id"]), f"{row}")
        of_failure = (1.0, end["end_us"], end["outcome"], end["collision_track"], 1) if end["failed"] else (0.0, None, None, None, None)
        expect((row["failed"], row["share"], row["failed_us"], row["outcome"], row["partner"], row["seed"]) == (end["failed"], *of_failure), f"{row}, not {end}")
        expect(not end["failed"] or case["takeover_us"] < row["failed_us"] <= case["takeover_us"] + 12_000_000, f"{row}")
    expect(sorted(row["position"] for row in rows.values() if row["failed"]) == [0, 1, 2, 3] and rows["lead-01"]["position"] is None, f"{rows}")
    # that a policy fails nowhere is worth a file, too: it takes the place of one with failures
    expect([(row["clip_id"], row["failed"]) for row in _signal(data, "found--route_idm").to_pylist()] == [(clip, False) for clip in FIVE], "route_idm")

    calls.clear()
    failures.search(suite, ["constant_velocity"], data, runs=runs)
    again = _signal(data, "found--constant_velocity").to_pylist()
    expect(calls == [] and [{**row, "found_at": None} for row in again] == [{**row, "found_at": None} for row in rows.values()], f"{calls}, {again}")


def test_what_says_nothing_about_the_policy_is_no_failure(data, pretend, tmp_path, capsys):  # noqa: F811
    import failures
    import registered

    suite, runs = searched(data, "found", data.list_clips()), str(tmp_path / "runs")
    of = {case["clip_id"]: case["episode_id"] for case in suite["cases"]}
    pretend(broken={of["crossing-02"]}, faults={of["bend-03"]})         # for everybody, and so for the recorded driver as well
    failures.search(suite, ["stationary"], data, runs=runs)
    pretend(calls := [], faults={of["standing-02"]})                    # nobody's fault but its own
    capsys.readouterr()
    out = failures.search(suite, ["constant_velocity"], data, runs=runs)
    said = capsys.readouterr().out
    rows = {row["clip_id"]: row for row in _signal(data, "found--constant_velocity").to_pylist()}
    expect(set(suite["clips"]) - set(rows) == {"crossing-02", "bend-03", "standing-02"}, f"{set(suite['clips']) - set(rows)}")
    expect(out["failed"]["constant_velocity"] == 38 == sum(row["failed"] for row in rows.values()) and "38 of 48 clips" in said, said)
    expect("Its own program ended 1 case, which counts for nothing" in said, said)
    expect(of["crossing-02"] not in {episode for episode, _ in calls} and len(calls) == 50, f"{len(calls)} cases have been driven")
    expect(sorted(row["position"] for row in rows.values() if row["failed"]) == list(range(38)), "only clips with a failure have a turn")
    turns = [row["clip_id"] for row in sorted((row for row in rows.values() if row["failed"]), key=lambda row: row["position"])]
    expect(len({clip[:-3] for clip in turns[:9]}) == 4 and turns != sorted(turns), f"kind after kind: {turns}")

    # if nothing is left, there is no file, and one from before stays
    failing = searched(data, "few", ["crossing-01", "standing-01"], without=[])
    pretend()
    failures.search(failing, ["constant_velocity"], data, runs=runs)
    before = _signal(data, "few--constant_velocity")
    pretend(faults={case["episode_id"] for case in failing["cases"]})
    with pytest.raises(registered.Stop, match="there is no clip in few by which stationary could be judged"):
        failures.search(failing, ["stationary"], data, runs=runs)
    expect(sorted(os.listdir(os.path.join(data.root, ".failures"))) == [
        "few--constant_velocity.parquet", "found--constant_velocity.parquet", "found--stationary.parquet"] and _signal(data, "few--constant_velocity") == before, "files")
    with pytest.raises(registered.Stop, match="something is wrong with the suite or with the simulation"):       # not even the recorded driver
        failures.search(searched(data, "none", ["crossing-01", "standing-01"], drive_s=11.0), ["constant_velocity"], data, runs=runs)


def test_failures_of_several_clips_of_a_drive_come_one_after_the_other(evaluation, adapter):  # noqa: F811
    """Each drive has had one before any drive gets another."""
    import failures

    drives = Drives(adapter)
    clips = [clip for clip in drives.list_clips() if not clip.startswith("bend")]
    suite = {**_suite({clip: {} for clip in clips}), "sha256": "x"}
    run = {"policy": "p", "suite": "mine", "suite_sha256": "x", "level": "closed_loop_tracks", "run_id": "r", "fingerprint": "f", "weights": {"sha256": "w"}}
    order = {}
    for turn in (clips, random.Random(1).sample(clips, len(clips))):
        found = failures.by_clip(suite, [{**row, "reason": None} for row in _ends(suite, dict.fromkeys(turn, True))])
        rows = failures.signal(drives, suite, run, {clip: found[clip] for clip in turn})
        expect({row["clip_id"]: row["drive_id"] for row in rows} == {clip: suite["clips"][clip]["drive"] for clip in clips}, f"{rows[0]}")
        order[tuple(turn)] = [row["clip_id"] for row in sorted(rows, key=lambda row: row["position"])]
        expect({row["weights"] for row in rows} == {"w"} and {row["failed_us"] for row in rows} == {7_500_000}, f"{rows[0]}")
    one, other = order.values()
    expect(one == other and sorted(one) == sorted(clips) and one != clips, f"{one}")
    expect([len({of_drive(clip) for clip in one[k:k + 12]}) for k in range(0, 48, 12)] == [12] * 4, f"{one}")


def test_a_search_on_the_command_line(data, tmp_path, capsys):  # noqa: F811
    """In open loop, which needs no simulator."""
    import failures
    import run_suite
    import suites

    suite = searched(data, "found", FIVE, level="open_loop")
    search = ["found", "--policy", "constant_velocity,,constant_velocity", "--root", data.root, "--runs", str(tmp_path / "runs")]
    failures.main(search)
    said = capsys.readouterr().out
    table = _signal(data, "found--constant_velocity").to_pylist()
    expect("found: in which clips do these policies fail? constant_velocity\n" in said and "  note              in open loop nobody drives." in said
           and "when it is scored the next time" in said and f"{data.root}/.failures/found--constant_velocity.parquet" in said, said)
    [folder] = [name for name in os.listdir(tmp_path / "runs") if "constant_velocity" in name]
    planned = {row["episode_id"]: row for row in run_suite.rows_of(str(tmp_path / "runs" / folder)).values()}
    several = 0
    for row in table:
        cases = [planned[case["episode_id"]] for case in suite["cases"] if case["clip_id"] == row["clip_id"]]
        first = next((case for case in cases if case["failed"]), cases[0])
        several += len(cases) > 1 and first is not cases[0]
        expect((row["failed"], row["episode_id"], row["start_us"], row["failed_us"]) == (
            first["failed"], first["episode_id"], first["t0_us"], first["collision_t_us"] if first["failed"] else None), f"{row}, not {first}")
        expect(row["outcome"] == ("collision" if row["failed"] else None) and row["partner"] == (first["collision_track"] if row["failed"] else None), f"{row}")
    expect(0 < sum(row["failed"] for row in table) < 5 and several, f"test setup: {table}")

    judged(data, "judges", ["lead-02"])
    for wrong, says in (
            (["judges", *search[1:]], "judges is for judging policies, and what is found here is trained on. suites.py builds a suite for finding failures with --discovery"),
            (["found", "--policy", "constant_velocity,replay_human", *search[3:]], "replay_human is the recorded driver"),
            (["found", "--policy", "nobody", *search[3:]], "nobody"), (["nowhere", *search[1:]], "there is no suite 'nowhere'"),
            (["found", "--policy", "constant_velocity,stationary", "--policy-at", "here:1", *search[3:]], "are about one policy: give one"),
            ([x for x in search if x not in ("--root", data.root)], "--root has to name one for its signal files")):
        with pytest.raises(SystemExit) as end:
            failures.main(wrong)
        expect(says in str(end.value.code), f"{wrong}: {end.value.code}")
    expect(os.listdir(os.path.join(data.root, ".failures")) == ["found--constant_velocity.parquet"], "something has been written")
    # a policy that cannot run on the suite is found out before anybody drives
    closed = searched(data, "closed", FIVE[:2])
    with pytest.raises(run_suite.RunError, match="vavam cannot run on closed"):
        failures.check(closed, ["constant_velocity", "vavam"])
    expect(suites.for_discovery(closed), "test setup")


def test_a_search_says_what_the_policy_has_seen_already(data, trained, tmp_path, capsys):  # noqa: F811
    """After training, in the clips that it was trained on."""
    import failures
    import manifests
    import suites

    searched(data, "found", FIVE, level="open_loop")
    suites.save(manifests.build(data, "train", FIVE[:2]))
    trained("constant_velocity", {"synthetic": ["train"]})
    failures.main(["found", "--policy", "constant_velocity,stationary", "--root", data.root, "--runs", str(tmp_path / "runs")])
    said = capsys.readouterr().out
    expect("  note              constant_velocity: trained on 2 of the 5 clips in found, or on others from the same drives (training manifest train). "
           "How it does there says little about other clips\n" in said and "stationary: trained on" not in said, said)


def test_the_policy_may_run_elsewhere_and_the_recorded_driver_does_not(data, tmp_path, monkeypatch):  # noqa: F811
    import failures
    import run_suite

    searched(data, "found", FIVE[:2], level="open_loop")
    asked = []

    def here(suite, policy, *, policy_python=None, policy_at=None, run=run_suite.run, **how):
        asked.append((policy, policy_python, policy_at, how["seeds"]))
        return run(suite, policy, **how)

    monkeypatch.setattr(run_suite, "run", here)
    for options, *where, seeds in ((["--policy-at", "there:5000", "--seeds", "3"], None, "there:5000", 3), (["--policy-python", "/its/python"], "/its/python", None, 1)):
        asked.clear()
        failures.main(["found", "--policy", "constant_velocity", "--root", data.root, "--runs", str(tmp_path / "runs"), *options])
        expect(asked == [("replay_human", None, None, seeds), ("constant_velocity", *where, seeds)], f"{asked}")


@pytest.mark.skipif("ALPASIM_PYTHON" not in os.environ, reason="ALPASIM_PYTHON does not name a Python with AlpaSim")
def test_failures_are_found_in_alpasim(data, tmp_path, monkeypatch, capsys):  # noqa: F811
    """For all other tests the drives are made up."""
    import failures
    import run_suite

    monkeypatch.setattr(run_suite, "SCENES_AT_ONCE", 3)
    suite = searched(data, "found", FIVE)
    failures.main(["found", "--policy", "constant_velocity", "--root", data.root, "--runs", str(tmp_path / "runs")])
    rows = {row["clip_id"]: row for row in _signal(data, "found--constant_velocity").to_pylist()}
    expect({clip: row["outcome"] for clip, row in rows.items()} == {
        "lead-01": None, "braking-02": "collision", "standing-03": "collision", "crossing-04": "collision", "bend-04": "off-road"}, f"{rows}")
    for case in suite["cases"]:
        row, sc = rows[case["clip_id"]], data.load(case["clip_id"])
        if row["outcome"] == "collision":
            partner = next(box for box in sc.agents[row["partner"]] if box.t_us >= row["failed_us"])
            start = sc.ego_at(case["takeover_us"])
            seconds = (row["failed_us"] - case["takeover_us"]) / 1e6
            apart = ((start.x + seconds * start.vx - partner.x) ** 2 + (start.y + seconds * start.vy - partner.y) ** 2) ** 0.5
            expect(apart < 7, f"{case['clip_id']}: {row['partner']} is {apart:.1f} m away when it is hit")


def test_the_commands_in_the_documents_are_ones_that_the_programs_know(evaluation, monkeypatch):
    """Those for suites, failures and manifests. Each is read as the program would read it, and not run."""
    import argparse
    import importlib

    class Understood(Exception):
        pass

    def only_read(parser, arguments=None, namespace=None, read=argparse.ArgumentParser.parse_args):
        raise Understood(read(parser, arguments, namespace))

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", only_read)
    for document, least in (("README.md", {"failures", "manifests", "suites"}), ("PROVING_GROUND.md", {"suites"})):
        text = (LAKEHOUSE / "evaluation" / document).read_text(encoding="utf-8").replace("\\\n", " ")
        commands = re.findall(r"^python (failures|manifests|suites)\.py (.+)$", text, re.M)
        expect({program for program, _ in commands} >= least, f"{document}: {commands}")
        for program, options in commands:
            with pytest.raises(Understood) as end:
                importlib.import_module(program).main(shlex.split(options, comments=True))
            if program == "failures":
                expect(end.value.args[0].suite == "discovery", f"{document}: {options}")
                expect(any("--discovery" in how and how.startswith("build discovery ") for what, how in commands if what == "suites"),
                       f"{document} does not say where the suite comes from")
