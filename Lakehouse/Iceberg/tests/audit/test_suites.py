"""A suite is the same list of cases for everybody and for good."""
import dataclasses
import json
import os

import pytest

from .contracts import expect

pytest.importorskip("grpc")
pytest.importorskip("numpy")
pytest.importorskip("yaml")


@pytest.fixture
def adapter(evaluation):
    from synthetic import SyntheticAdapter

    return SyntheticAdapter()


class _Changed:
    """An adapter whose clips have been changed by change(clip_id, scenario)."""
    name = "synthetic"

    def __init__(self, adapter, change):
        self.adapter, self.change = adapter, change

    def load(self, clip_id):
        return self.change(clip_id, self.adapter.load(clip_id))

    def clip_info(self, clip_id):
        return self.adapter.clip_info(clip_id)


@pytest.mark.parametrize("name", ["synthetic-open", "synthetic-closed", "synthetic-images"])
def test_a_suite_in_the_repository_can_be_built_again(adapter, name):
    """On every machine, too: its hash covers the content of every clip."""
    import suites

    frozen = suites.load(name)
    length = {k: frozen[k] for k in ("horizon_s", "drive_s", "takeover_s", "history_s") if k in frozen}
    built = suites.build(adapter, name, frozen["level"], [*frozen["clips"], *(x["clip_id"] for x in frozen["left_out"])],
                         title=frozen["title"], **length)
    changed = {k for k in frozen if k != "sha256" and frozen[k] != built[k]}
    expect(built == frozen, f"{changed} changed. If that is on purpose, the suite needs a new name")
    expect(set(suites.names()) == {"synthetic-open", "synthetic-closed", "synthetic-images"}, f"{suites.names()}: add it here")


def test_policies_with_different_horizons_share_every_decision(adapter):
    """The reason for suites: left to themselves, they share none."""
    import evaluator
    import policies
    import suites

    suite, scored = suites.load("synthetic-open"), {}
    longest = suite["horizon_s"]
    for horizon_s, dt_s in ((3.0, 0.5), (4.0, 0.5), (longest, 0.1)):
        for case in suite["cases"][::4]:
            sc = adapter.load(case["clip_id"])
            row = evaluator.score_decision(policies.ReplayHuman(), sc, case["t0_us"], horizon_s=horizon_s, dt_s=dt_s)
            expect(row["status"] == "scored" and row["mf_pdms"] >= 1 - 1e-9, f"{horizon_s} s: {case} {row['reason']} {row['mf_pdms']}")
            scored.setdefault(horizon_s, set()).add(case["episode_id"])
    expect(scored[3.0] == scored[4.0] == scored[longest] and len(scored[3.0]) == 45, f"{ {k: len(v) for k, v in scored.items()} }")
    sc = adapter.load("lead-01")
    own = [set(evaluator.decision_times(sc, horizon_s=h)) for h in (3.0, 4.0)]
    expect(not own[0] & own[1], "they share decisions without a suite, too: what is it for?")
    for case in suite["cases"]:
        sc = adapter.load(case["clip_id"])
        expect(any(e.t_us == case["t0_us"] for e in sc.ego), f"{case}: no pose was recorded then")
        seen = sc.sensor_span_us()
        expect(seen[0] <= case["t0_us"] - suite["history_s"] * 1e6 and case["t0_us"] + longest * 1e6 <= sc.ego[-1].t_us, f"{case}")


def test_the_closed_loop_suites_are_about_the_same_moments(adapter):
    import closed_loop
    import suites

    tracks, images = suites.load("synthetic-closed"), suites.load("synthetic-images")
    moments = {c["clip_id"]: c["takeover_us"] for c in tracks["cases"]}
    expect(len(moments) == 60 and all(moments[c["clip_id"]] == c["takeover_us"] for c in images["cases"]), "other moments")
    expect({c["episode_id"] for c in tracks["cases"]}.isdisjoint(c["episode_id"] for c in images["cases"]), "one id, two episodes")
    for suite in (tracks, images):
        for case in suite["cases"]:
            why = closed_loop.not_covered(adapter.load(case["clip_id"]), case["takeover_us"], suite["history_s"], suite["drive_s"])
            expect(why is None, f"{case}: {why}")


def test_what_has_been_edited_is_refused(adapter, tmp_path):
    import suites

    suite = suites.build(adapter, "mine", "open_loop", ["lead-01", "bend-02"])
    path = suites.save(suite, str(tmp_path))
    expect(suites.load(path) == suite and suites.save(suite, str(tmp_path)) == path, "the same suite again is no change")
    text = open(path).read()
    for old, new in (('"clip_id": "lead-01"', '"clip_id": "lead-02"'), ('"horizon_s": 6.4', '"horizon_s": 4.0'),
                     ('"left_out": []', '"left_out": [], "note": "harmless"')):
        expect(old in text, old)
        with open(path, "w") as fh:
            fh.write(text.replace(old, new, 1))
        with pytest.raises(suites.SuiteError, match="edited"):
            suites.load(path)
    with open(path, "w") as fh:
        fh.write(text)
    other = suites.build(adapter, "mine", "open_loop", ["lead-01"])
    with pytest.raises(suites.SuiteError, match="another name"):
        suites.save(other, str(tmp_path))
    expect(suites.load(path) == suite, "it has been overwritten")
    with pytest.raises(suites.SuiteError, match="no suite"):
        suites.load("no-such-suite")


def test_a_clip_that_has_changed_is_refused(adapter):
    import suites

    suite = suites.build(adapter, "mine", "closed_loop_tracks", ["standing-01"])
    sc = suites.verified(suite, adapter, "standing-01")
    first = dataclasses.replace(sc.ego[3], x=sc.ego[3].x + 0.01)
    box = {k: [dataclasses.replace(b, width=b.width + 0.01) for b in t] if k == "standing-0" else t for k, t in sc.agents.items()}
    camera = {k: dataclasses.replace(c, fx=c.fx + 1) for k, c in sc.cameras.items()}
    changes = {
        "a pose": {"ego": [*sc.ego[:3], first, *sc.ego[4:]]}, "a box": {"agents": box}, "a track": {"agents": {}},
        "the vehicle": {"ego_center": 1.0}, "the route": {"route": sc.route[:-1]}, "no route": {"route": None},
        "the road": {"road_edges": sc.road_edges[:1]}, "no road": {"road_edges": None}, "the camera": {"cameras": camera},
        "a speed": {"ego": [dataclasses.replace(e, vx=e.vx + 0.01) for e in sc.ego]}}
    for what, change in changes.items():
        expect(suites.content(dataclasses.replace(sc, **change)) != suites.content(sc), f"{what} has changed, the hash has not")
    with pytest.raises(suites.SuiteError, match="is not what it was"):
        suites.verified(suite, _Changed(adapter, lambda k, s: dataclasses.replace(s, route=None)), "standing-01")
    with pytest.raises(suites.SuiteError, match="no ego motion"):
        suites.verified(suite, _Changed(adapter, lambda k, s: None), "standing-01")
    # Another last digit, as another machine may compute it, is no change.
    near = dataclasses.replace(sc, ego=[dataclasses.replace(e, yaw=e.yaw + 1e-9, vx=e.vx - 1e-9) for e in sc.ego])
    expect(suites.content(near) == suites.content(sc), "a rounding error counts as a change")


def test_clips_that_no_policy_can_be_judged_on_are_left_out(adapter):
    import suites

    def change(clip_id, sc):
        if clip_id == "lead-01":                # somebody stands in the way of the recorded driver
            e = sc.ego_at(12_000_000)
            blocks = [dataclasses.replace(b, track_id="wall", x=e.x, y=e.y) for b in sc.agents["lead"]]
            return dataclasses.replace(sc, agents={**sc.agents, "wall": blocks})
        if clip_id == "lead-02":                # labels for half of the clip
            return dataclasses.replace(sc, agents={k: [b for b in t if b.t_us < 9_000_000] for k, t in sc.agents.items()})
        if clip_id == "lead-03":                # a road that the recorded driver leaves
            return dataclasses.replace(sc, road_edges=[[(x + 1.0, y) for x, y in sc.route]])
        return None if clip_id == "lead-04" else sc

    clips, changed = ["lead-01", "lead-02", "lead-03", "lead-04", "lead-05"], _Changed(adapter, change)
    closed = suites.build(changed, "mine", "closed_loop_tracks", clips)
    why = {x["clip_id"]: (x["reason"], x["detail"]) for x in closed["left_out"]}
    expect(why["lead-01"] == ("recorded_failure", "collision wall") and why["lead-03"] == ("recorded_failure", "off-road"), f"{why}")
    expect(why["lead-02"][0] == "not_covered" and why["lead-04"] == ("no_data", None), f"{why}")
    expect(list(closed["clips"]) == ["lead-05"] == [c["clip_id"] for c in closed["cases"]], f"{closed['cases']}")
    opened = suites.build(changed, "mine", "open_loop", clips)
    expect({x["clip_id"]: x["reason"] for x in opened["left_out"]} == {"lead-02": "too_short", "lead-04": "no_data"}, f"{opened['left_out']}")
    for clips, why in ((["lead-04"], "none of 1 clips"), (["lead-05", "lead-05"], "twice")):
        with pytest.raises(suites.SuiteError, match=why):
            suites.build(changed, "mine", "open_loop", clips)
    with pytest.raises(suites.SuiteError, match="open_loop"):
        suites.build(adapter, "mine", "open", ["lead-05"])


def test_a_suite_can_be_read_elsewhere(adapter, tmp_path, monkeypatch):
    pq = pytest.importorskip("pyarrow.parquet")
    import suites

    monkeypatch.setattr(suites, "FOLDER", str(tmp_path / "suites"))
    listed = tmp_path / "clips.csv"
    listed.write_text("lead-01,0.9\nbend-01,0.8\n\n")
    suites.main(["build", "two", "--dataset", "synthetic", "--level", "closed_loop_tracks", "--clips", str(listed),
                 "--takeover-s", "5", "--drive-s", "8", "--folder", str(tmp_path / "suites")])
    suites.main(["check"])
    suites.main(["export", "two", "--out", str(tmp_path / "out")])
    rows = pq.read_table(tmp_path / "out" / "two.parquet").to_pylist()
    suite = suites.load("two")
    expect([(r["episode_id"], r["takeover_us"], r["drive_s"], r["drive_id"], r["situation"]) for r in rows] == [
        ("lead-01:tracks:6000000", 6_000_000, 8.0, "lead-01", "lead"), ("bend-01:tracks:6000000", 6_000_000, 8.0, "bend-01", "bend")], f"{rows}")
    expect({r["suite_sha256"] for r in rows} == {suite["sha256"]}, f"{rows}")
    expect((tmp_path / "out" / "two.txt").read_text() == "lead-01\nbend-01\n", "the list of clips")
    path = os.path.join(suites.FOLDER, "two.json")
    content = json.loads(open(path).read())
    content["clips"]["lead-01"]["content"] = "0" * 64
    with open(path, "w") as fh:
        json.dump({**content, "sha256": suites._hash(content)}, fh)
    with pytest.raises(SystemExit, match="is not what it was"):
        suites.main(["check"])
