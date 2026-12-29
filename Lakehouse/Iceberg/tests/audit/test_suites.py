"""A suite is the same list of cases for everybody and for good."""
import dataclasses
import json
import math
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


@pytest.fixture
def folders(evaluation, tmp_path, monkeypatch):
    """Suites and training manifests of our own, whatever somebody has built in the project."""
    import suites

    monkeypatch.setattr(suites, "FOLDER", str(tmp_path / "suites"))
    monkeypatch.setattr(suites, "MANIFESTS", str(tmp_path / "manifests"))
    return tmp_path


class _Changed:
    """An adapter whose clips have been changed by change(clip_id, scenario)."""
    name = "synthetic"

    def __init__(self, adapter, change):
        self.adapter, self.change = adapter, change

    def load(self, clip_id):
        return self.change(clip_id, self.adapter.load(clip_id))

    def clip_info(self, clip_id):
        return self.adapter.clip_info(clip_id)


FROZEN = ["synthetic-busy", "synthetic-closed", "synthetic-images", "synthetic-open", "synthetic-quiet"]


@pytest.mark.parametrize("name", FROZEN)
def test_a_suite_in_the_repository_can_be_built_again(adapter, name):
    """On every machine, too: its hash covers the content of every clip."""
    import suites

    frozen = suites.load(name)
    length = {k: frozen[k] for k in ("horizon_s", "drive_s", "takeover_s", "history_s") if k in frozen}
    built = suites.build(adapter, name, frozen["level"], [*frozen["clips"], *(x["clip_id"] for x in frozen["left_out"])],
                         title=frozen["title"], **length)
    changed = {k for k in frozen if k != "sha256" and frozen[k] != built[k]}
    expect(built == frozen, f"{changed} changed. If that is on purpose, the suite needs a new name")
    here = [name for name in suites.names() if name.startswith("synthetic-")]      # Git ignores all others
    expect(here == FROZEN, f"{here}: add it here")


def test_the_two_suites_that_are_compared_share_no_clip(evaluation):
    """In every clip of the first one somebody gets in the way, in the second one in six of thirty."""
    import collections

    import suites

    busy, quiet = (suites.load(f"synthetic-{name}") for name in ("busy", "quiet"))
    expect(not set(busy["clips"]) & set(quiet["clips"]) and len(busy["cases"]) == len(quiet["cases"]) == 30, "one clip in both")
    kinds = [dict(collections.Counter(clip["situation"] for clip in suite["clips"].values())) for suite in (busy, quiet)]
    expect(kinds == [{"braking": 10, "crossing": 10, "standing": 10}, {"bend": 12, "braking": 2, "crossing": 2, "lead": 12, "standing": 2}], f"{kinds}")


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
    # whoever builds it is told
    expect("; left out: 2 x the recorded drive itself fails here, 1 x ego motion or labels do not reach from the decision to the horizon, "
           "1 x the clip has no ego motion" in suites._count(closed), suites._count(closed))
    opened = suites.build(changed, "mine", "open_loop", clips)
    expect({x["clip_id"]: x["reason"] for x in opened["left_out"]} == {"lead-02": "too_short", "lead-04": "no_data"}, f"{opened['left_out']}")
    for clips, why in ((["lead-04"], "none of 1 clips"), (["lead-05", "lead-05"], "twice")):
        with pytest.raises(suites.SuiteError, match=why):
            suites.build(changed, "mine", "open_loop", clips)
    with pytest.raises(suites.SuiteError, match="open_loop"):
        suites.build(adapter, "mine", "open", ["lead-05"])


def test_a_clip_is_left_out_if_its_driver_reverses_in_the_drive(adapter):
    """AlpaSim would refuse it for every policy, and the run would never be complete."""
    import suites

    def reverses(from_s, to_s, by_m):
        """Goes on until from_s, then back by so many metres until to_s, and from there on as before."""
        def change(clip_id, sc):
            start, ego = sc.ego[0].t_us, []
            at = sc.ego_at(start + round(from_s * 1e6))
            c, s = math.cos(at.yaw), math.sin(at.yaw)
            for e in sc.ego:
                back = by_m * min(1.0, max(0.0, ((e.t_us - start) / 1e6 - from_s) / (to_s - from_s)))
                ego.append(e if back == 0 else dataclasses.replace(e, x=at.x - c * back, y=at.y - s * back) if back < by_m else
                           dataclasses.replace(e, x=e.x - c * by_m, y=e.y - s * by_m))
            return dataclasses.replace(sc, ego=ego, road_edges=None, agents={"far": [
                dataclasses.replace(b, track_id="far", x=b.x + 500, y=b.y + 500) for b in sc.agents["lead"]]})
        return change

    # The policy takes over 4 s into the clip and has seen 3 s of it. The drive ends after 16 s, the clip after 20 s.
    for when, why in ({(6.0, 9.0, 1.0): "6.", (6.0, 9.0, 0.1): None, (0.0, 0.4, 1.0): None, (1.5, 2.5, 0.5): "2.", (17.0, 19.0, 2.0): "17."}).items():
        try:
            suite = suites.build(_Changed(adapter, reverses(*when)), "mine", "closed_loop_tracks", ["lead-05"], history_s=3.0)
            left = suite["left_out"]
        except suites.SuiteError as error:
            left = str(error)
        expect(left == [] if why is None else f"'reason': 'turns_back', 'detail': '{why}" in left, f"{when}: {left}")
    opened = suites.build(_Changed(adapter, reverses(6.0, 9.0, 1.0)), "mine", "open_loop", ["lead-05"])
    expect(opened["cases"] and not opened["left_out"], "in open loop nobody drives, and no route is made of the path")
    expect("reverses" in suites.left_out({"left_out": [{"reason": "turns_back"}]}), "whoever builds it is told")


def test_a_suite_can_be_read_elsewhere(adapter, folders, tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    import suites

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


def _release(gold, others=(), dataset="synthetic"):
    """A Gold release as release_gold.py writes it, from {clip: moment with the heaviest traffic}."""
    import suites

    clips = [{"clip_id": clip, "gold": clip in gold, "difficulty": 0.9 if clip in gold else 0.2, "traffic": 0.9, "perception": 0.1,
              "peak_us": peak, "why": "traffic" if clip in gold else None} for clip, peak in sorted({**gold, **dict(others)}.items())]
    release = {"release": "2027-01", "dataset": dataset, "threshold": 0.9, "clips": clips}
    return {**release, "sha256": suites._hash(release)}


class _Drives(_Changed):
    """The clips x-01 to x-09 are from one drive, and x-10 to x-12 from another."""
    drives_known = True

    def __init__(self, adapter):
        super().__init__(adapter, lambda clip_id, sc: dataclasses.replace(sc, meta={}))

    def clip_info(self, clip_id):
        from scenario import ClipInfo

        known = self.drives_known and clip_id in self.adapter.list_clips()
        return dataclasses.replace(super().clip_info(clip_id), drive_id=clip_id[:-1]) if known else ClipInfo()


def test_a_policy_takes_over_before_the_moment_that_made_the_clip_gold(adapter):
    """The clips begin at 1 s and end at 21 s, so a drive of 12 s begins at 8.9 s at the latest."""
    import suites

    peaks = {"standing-01": 11_000_000, "standing-02": 18_000_000, "standing-03": None, "standing-04": 7_600_000,
             "standing-05": 7_500_000, "standing-06": 1_200_000}
    release = _release(peaks, {"bend-01": 11_000_000, "bend-02": None})

    def built(clips="gold", level="closed_loop_tracks", **options):
        suite = suites.build(adapter, "mine", level, clips, release=release, **options)
        expect((suite["release"], suite["release_sha256"]) == ("2027-01", release["sha256"]), f"{suite}")
        return suite, {c["clip_id"]: c.get("takeover_us") for c in suite["cases"]}, {x["clip_id"]: x["reason"] for x in suite["left_out"]}

    suite, starts, left = built()
    expect(starts == {"standing-01": 8_000_000, "standing-02": 8_900_000, "standing-03": 5_000_000, "standing-04": 4_600_000},
           f"3 s before it, or as late as a drive fits in, or 4 s after the start: {starts}")
    expect(left == {"standing-05": "early_peak", "standing-06": "early_peak"} and suite["lead_s"] == 3.0, f"{suite['left_out']}")
    expect({x["clip_id"]: x["detail"] for x in suite["left_out"]}["standing-05"] == "6.5 s after its start", f"{suite['left_out']}")
    expect({c["clip_id"]: c["peak_us"] for c in suite["cases"]} == {k: v for k, v in peaks.items() if k in starts}, f"{suite['cases']}")
    expect("too early" in suites._count(suite) and "from the Gold release 2027-01" in suites._count(suite)
           and "all 6 clips in Gold" in suites._count(suite), suites._count(suite))
    expect(built(lead_s=5.0)[1]["standing-01"] == 6_000_000 and built(takeover_s=6.0)[1]["standing-03"] == 7_000_000, "other lengths")
    expect(built("control")[1] == {"bend-01": 8_000_000, "bend-02": 5_000_000}, "the same rule for clips outside Gold")
    expect(set(built("all")[1]) == {*starts, "bend-01", "bend-02"} and list(built(["bend-02"])[1]) == ["bend-02"], "all, or some")
    with pytest.raises(suites.SuiteError, match="not_covered"):         # it is too short for any moment: this one is not to blame
        built(["standing-01"], drive_s=17.0)

    # in open loop a policy is asked all along the clip, so that suite has the cases that it always had
    suite, *_ = built(level="open_loop")
    without = suites.build(adapter, "mine", "open_loop", list(peaks))
    expect(suite["cases"] == without["cases"] and "lead_s" not in suite and "release" not in without, "open loop")


def test_what_brought_a_clip_into_gold_is_its_situation_unless_the_dataset_says_more(adapter):
    import suites

    release = _release({"standing-01": 11_000_000}, {"bend-01": None})
    kinds = {}
    for name, data in (("synthetic", adapter), ("recorded", _Drives(adapter))):
        suite = suites.build(data, "mine", "closed_loop_tracks", "all", release=release)
        kinds[name] = {clip: about["situation"] for clip, about in suite["clips"].items()}
    expect(kinds == {"synthetic": {"standing-01": "standing", "bend-01": "bend"},
                     "recorded": {"standing-01": "traffic", "bend-01": None}}, f"{kinds}")


def test_each_suite_draws_for_itself(adapter):
    """In an order that all suites share, the clips that an earlier one has taken are missing at the front, and so are all of their kind."""
    import suites

    def build(name, **how):
        return set(suites.build(adapter, name, "open_loop", adapter.list_clips(), draw=20, **how)["clips"])

    expect(build("mine") == build("mine") != build("another"), "the name decides which clips come first")
    clips = [f"clip-{n}" for n in range(3_000)]
    gold = clips[::5]
    early = set(suites._at_random(adapter, gold, "early")[:300])
    left = [clip for clip in clips if clip not in early]
    late = suites._at_random(adapter, left, "late")[:500]
    expect(30 < len(set(late) & set(gold)) < 80, f"300 of the 2,700 clips that are left are in Gold, and {len(set(late) & set(gold))} of the 500 drawn")


def test_clips_are_drawn_the_same_way_every_time_and_drive_by_drive(adapter, monkeypatch, tmp_path):
    import suites

    drives, clips = _Drives(adapter), [f"{kind}-{i:02d}" for kind in ("lead", "bend", "standing") for i in range(1, 13)]

    def drawn(n, of=clips, **options):
        return list(suites.build(drives, "mine", "open_loop", of, draw=n, **options)["clips"])

    six = drawn(6)
    expect(sorted(clip[:-1] for clip in six) == ["bend-0", "bend-1", "lead-0", "lead-1", "standing-0", "standing-1"], f"{six}")
    expect(drawn(6, list(reversed(clips))) == six and drawn(12)[:6] == six, "another draw, or more clips, and others come first")
    expect(sorted(drawn(36)) == sorted(clips) and drawn(36) != clips and drawn(36) != sorted(clips), "that is no draw")
    expect(len({clip[:-1] for clip in drawn(12)[6:]}) == 6, "the second clips of the six drives")
    each = list(suites.build(adapter, "mine", "open_loop", clips, draw=9)["clips"])       # every clip is a drive of its own
    expect({clip[:-3] for clip in each} == {"lead", "bend", "standing"}, f"the order says something about the clips: {each}")
    # a clip that leaves the list takes nobody else's place but its own
    expect(drawn(5, [clip for clip in clips if clip != six[0]])[:2] != six[:2] and set(six[1:]) <= set(
        drawn(6, [clip for clip in clips if clip != six[0]])), "the other clips have changed as well")
    suite = suites.build(drives, "mine", "open_loop", clips, draw=6)
    expect(suite["chosen"] == "6 drawn from 36 listed clips" and "release" not in suite, f"{suite['chosen']}")
    for n, why in ((37, "36 of 36 clips have a case, not 37"), (0, "0 clips cannot be drawn"), (-1, "cannot be drawn")):
        with pytest.raises(suites.SuiteError, match=why):
            drawn(n)
    # clips without a case do not count: the next one takes their place
    early = _release({clip: 2_000_000 if clip in six[:2] else None for clip in clips})
    closed = suites.build(drives, "mine", "closed_loop_tracks", "gold", release=early, draw=6)
    expect(len(closed["clips"]) == 6 and [x["clip_id"] for x in closed["left_out"]] == six[:2] and closed["chosen"]
           == "6 drawn from 36 clips in Gold", f"{closed['clips']}")

    # the drives of another suite stay out, with all of their clips
    monkeypatch.setattr(suites, "FOLDER", str(tmp_path))
    suites.save({**suite, "name": "first", "sha256": suites._hash({**suite, "name": "first"})}, str(tmp_path))
    with pytest.raises(suites.SuiteError, match="no clip is left for mine: all 36 listed clips, 0 of them from other drives than first"):
        suites.build(drives, "mine", "open_loop", clips, without=["first"])
    two = suites.build(drives, "two", "open_loop", ["lead-01", "bend-12"])
    suites.save(two, str(tmp_path))
    rest = suites.build(drives, "mine", "open_loop", clips, without=["two"])
    expect({clip[:-1] for clip in rest["clips"]} == {"lead-1", "bend-0", "standing-0", "standing-1"}, f"{list(rest['clips'])}")
    expect(rest["chosen"] == "all 36 listed clips, 24 of them from other drives than two", rest["chosen"])
    # nor does a policy meet a drive that it was trained on, whichever clip of it that was
    seen = tmp_path / "trained_on.txt"
    seen.write_text("standing-11\nlead-12,train\nsomewhere-else-01\n")
    fresh = suites.build(drives, "mine", "open_loop", clips, without=[str(seen), "two"])
    expect({clip[:-1] for clip in fresh["clips"]} == {"bend-0", "standing-0"} and fresh["chosen"]
           == "all 36 listed clips, 18 of them from other drives than trained_on.txt (3 clips, 1 without a known drive), two",
           fresh["chosen"])
    seen.write_text("standing-11\nlead-12\n")
    expect("than trained_on.txt (2 clips), two" in suites.build(
        drives, "mine", "open_loop", clips, without=[str(seen), "two"])["chosen"], "all drives are known")
    drives.drives_known = False         # as in NVIDIA's dataset: only the clips themselves can be left out
    rest = suites.build(drives, "mine", "open_loop", clips, without=[str(seen)])
    expect(set(clips) - set(rest["clips"]) == {"standing-11", "lead-12"} and rest["note"] == suites.NO_DRIVES and rest["chosen"]
           == "all 36 listed clips, 34 of them from other drives than trained_on.txt (2 clips, 2 without a known drive)", rest["chosen"])
    (tmp_path / "clips.parquet").write_bytes(b"PAR1\x15\x04\xff\xfe")
    with pytest.raises(suites.SuiteError, match="clips.parquet is no text file with a clip id in each line"):
        suites.build(drives, "mine", "open_loop", clips, without=[str(tmp_path / "clips.parquet")])
    with pytest.raises(suites.SuiteError, match="there is no suite"):
        suites.build(drives, "mine", "open_loop", clips, without=[str(tmp_path / "missing.txt")])
    drives.name = "another"
    with pytest.raises(suites.SuiteError, match="two is a suite of synthetic, not of another"):
        suites.build(drives, "mine", "open_loop", clips, without=["two"])


def test_what_is_no_release_is_refused(adapter, tmp_path):
    import suites

    release, path = _release({"standing-01": 11_000_000}, {"bend-01": None}), tmp_path / "2027-01.json"
    path.write_text(json.dumps(release))
    expect(suites.load_release(str(path)) == release, "it does not come back")
    for text, why in ((json.dumps(release).replace("11000000", "12000000"), "has been edited"), ("{}", "cannot be read"),
                      ("[]", "cannot be read"), ("", "cannot be read"), ('{"release": "x"', "cannot be read")):
        path.write_text(text)
        with pytest.raises(suites.SuiteError, match=why):
            suites.load_release(str(path))
    with pytest.raises(suites.SuiteError, match="cannot be read"):
        suites.load_release(str(tmp_path / "nothing.json"))
    for clips, why in (("silver", "nor one of"), (["bend-01", "bend-07"], "1 of 2 clips are not in the release 2027-01")):
        with pytest.raises(suites.SuiteError, match=why):
            suites.build(adapter, "mine", "open_loop", clips, release=release)
    with pytest.raises(suites.SuiteError, match="'gold' is no list of clips, and there is no release"):
        suites.build(adapter, "mine", "open_loop", "gold")


def test_a_suite_from_a_release_on_the_command_line(adapter, folders, tmp_path, capsys):
    pq = pytest.importorskip("pyarrow.parquet")
    import suites

    path = tmp_path / "2027-01.json"
    # the first case has no moment: the exported table has the column all the same
    path.write_text(json.dumps(_release({"standing-01": None, "standing-02": 11_000_000, "standing-03": 12_000_000},
                                        {"bend-01": 11_000_000, "bend-02": None, "bend-03": 1})))
    build = ["build", "--level", "closed_loop_tracks", "--folder", suites.FOLDER]
    suites.main([*build, "gold-closed", "--release", str(path), "--clips", "gold", "--lead-s", "4"])
    suites.main([*build, "control-closed", "--release", str(path), "--clips", "control", "--draw", "1", "--without", "gold-closed"])
    suites.main(["check"])
    said = capsys.readouterr().out
    expect("1 drawn from 3 clips outside Gold, 3 of them from other drives than gold-closed" in said, said)
    suites.main(["export", "gold-closed", "--out", str(tmp_path)])
    rows = pq.read_table(tmp_path / "gold-closed.parquet").to_pylist()
    expect([(r["clip_id"], r["takeover_us"], r["peak_us"]) for r in rows] == [
        ("standing-01", 5_000_000, None), ("standing-02", 7_000_000, 11_000_000), ("standing-03", 8_000_000, 12_000_000)], f"{rows}")
    for arguments in (["--clips", "gold"], ["--clips", "gold", "--release", str(path), "--dataset", "synthetic"]):
        with pytest.raises(SystemExit):
            suites.main([*build, "no", *arguments])
    with pytest.raises(SystemExit, match="'gold' is no list of clips, and there is no release"):
        suites.main([*build, "no", "--clips", "gold", "--dataset", "synthetic"])
