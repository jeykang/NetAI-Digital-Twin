"""What a result says about each class of clips, and the page that leads from a verdict to the scenes behind it."""
import html
import json
import math
import os
import re
import shutil
import subprocess
import types

import pytest

from .contracts import expect
from .test_gate import _rate
from .test_run_suite import apart_at_the_end, fake_drives, pretend  # noqa: F401  pretend is a fixture
from .test_suites import _Drives, _release, adapter  # noqa: F401  a fixture, too

np = pytest.importorskip("numpy")
pytest.importorskip("grpc")
pytest.importorskip("yaml")


# ── many intervals at once ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("classes,drives", [(5, 8), (5, 40), (17, 8), (17, 30), (25, 12)])
def test_in_a_whole_table_of_classes_hardly_one_is_wrong(evaluation, classes, drives):
    """Exactly: two equal policies, and in one of the classes a "worse" or "better". At most one table in twenty may have one."""
    import intervals

    known = {}

    def distance(d):
        ends = int((d > 0).sum()), int((d < 0).sum())
        return known[ends] if ends in known else known.setdefault(ends, intervals.distance(d, 0.0))

    def tables(critical):
        return max(classes * 2 * _rate(lambda d: distance(d) >= critical, drives, (1.0, 0.0, -1.0), share, share)
                   for share in (0.03, 0.1, 0.3, 0.45))

    expect(tables(intervals.together(classes)) <= 0.05, f"{tables(intervals.together(classes))}")
    expect(classes < 17 or tables(intervals.CRITICAL) > 0.2, "nothing has to be done about many classes?")


def test_the_critical_value_grows_with_the_number_of_classes(evaluation):
    import intervals

    values = [intervals.together(n) for n in (0, 1, 2, 5, 17, 100)]
    expect(values[0] == values[1] == intervals.CRITICAL and values[1:] == sorted(set(values[1:])), f"{values}")
    expect(intervals.fewest_drives(0.10) == 42 and intervals.fewest_drives(0.10, intervals.together(17)) == 96, "drives for a pass")


@pytest.mark.parametrize("drives", [12, 40, 100])
def test_the_interval_of_a_share_holds_the_share(evaluation, drives):
    import intervals

    ends = [intervals.of_values([1.0] * failed + [0.0] * (drives - failed)) for failed in range(drives + 1)]
    expect(all(0.0 <= low <= failed / drives <= high <= 1.0 for failed, (low, high) in enumerate(ends)), f"{ends}")
    for share in (0.02, 0.1, 0.3, 0.5, 0.9):
        holds = sum(math.comb(drives, failed) * share ** failed * (1 - share) ** (drives - failed)
                    for failed, (low, high) in enumerate(ends) if low <= share <= high)
        expect(holds >= 0.945, f"{share} of {drives}: {holds}")
    # Nobody has failed so far. That is Wilson's interval for a share of zero
    c = intervals.CRITICAL ** 2
    expect(np.allclose(intervals.of_values([0.0] * drives), (0.0, c / (drives + c)), atol=1e-9), "zero is not zero")
    half = drives // 2
    low, high = intervals.of_values([1.0] * half + [0.0] * half, intervals.together(10))
    expect(low < ends[half][0] and high > ends[half][1], "one of ten intervals is as short as one alone")


# ── the classes of a suite ───────────────────────────────────────────────────────────────

def _suite(clips, **more):
    """A suite with one case for each clip. `clips` maps them to what is known about them. A drive is what comes before the dash."""
    return {"name": "mine", "dataset": "synthetic", "level": "closed_loop_tracks", "drive_s": 12.0, **more,
            "clips": {clip: {"drive": clip.split("-")[0], "situation": None, **about} for clip, about in clips.items()},
            "cases": [{"episode_id": f"{clip}:tracks:5000000", "clip_id": clip, "takeover_us": 5_000_000} for clip in clips]}


def _ends(suite, fails, *, seeds=1, score=0.9):
    """The rows of a policy. `fails` maps clips to True (None: nobody can judge it), or to the seeds in which it fails."""
    rows = []
    for case in suite["cases"]:
        for seed in range(1, seeds + 1):
            failed = fails.get(case["clip_id"], False)
            failed = failed if failed in (True, False, None) else seed in failed
            rows.append({**case, "drive_id": suite["clips"][case["clip_id"]]["drive"], "seed": seed, "failed": failed,
                         "score": None if failed is None else 0.0 if failed else score, "outcome": {True: "collision", False: "clean", None: None}[failed],
                         "collision_track": "car-7" if failed else None, "end_us": None if failed is None else 5_000_000 + (2_500_000 if failed else 12_000_000)})
    return rows


def _names(parts, *more):
    return [tuple(part[k] for k in ("aspect", "class", *more)) for part in parts]


def test_clips_fall_into_classes_by_what_the_suite_knows_of_them(evaluation):
    import classes
    import intervals

    suite = _suite({"a-1": {"situation": "bend", "condition": "night", "traffic": 0.4999, "perception": 1.0},
                    "b-1": {"situation": "lead", "condition": "day", "traffic": 0.5, "perception": 0.98},
                    "c-1": {"situation": "bend", "traffic": 0.9799, "perception": 0.0},
                    "d-1": {"situation": "bend", "condition": "dawn_dusk", "traffic": 0.9, "perception": 0.9}})
    parts = classes.split(suite)
    expect({(p["aspect"], p["class"]): sorted(clip[0] for clip in p["clips"]) for p in parts} == {
        ("all", "all"): ["a", "b", "c", "d"], ("situation", "bend"): ["a", "c", "d"], ("situation", "lead"): ["b"],
        ("condition", "day"): ["b"], ("condition", "dawn_dusk"): ["d"], ("condition", "night"): ["a"], ("condition", "not known"): ["c"],
        ("traffic", "0-50%"): ["a"], ("traffic", "50-90%"): ["b"], ("traffic", "90-98%"): ["c", "d"],
        ("perception", "0-50%"): ["c"], ("perception", "90-98%"): ["d"], ("perception", "98-100%"): ["a", "b"]}, f"{parts}")
    # in the order of the day and of the ranges, whichever clip comes first
    expect(_names(parts)[3:7] == [("condition", name) for name in ("day", "dawn_dusk", "night", "not known")], f"{_names(parts)}")
    expect(_names(parts, "position")[-3:] == [("perception", "0-50%", 0), ("perception", "90-98%", 2), ("perception", "98-100%", 3)], "positions")
    expect(parts[0]["critical"] == intervals.CRITICAL and {p["critical"] for p in parts[1:]} == {intervals.together(12)}, f"{parts}")

    # what is not known of any clip is no aspect, and a class with every clip is the suite once more
    suite = _suite({"a-1": {"situation": "bend", "traffic": 0.99}, "b-1": {"situation": "lead", "traffic": 0.99}, "c-1": {"traffic": 0.99}})
    parts = classes.split(suite)
    expect(_names(parts) == [("all", "all"), ("situation", "bend"), ("situation", "lead"), ("situation", "not known"), ("traffic", "98-100%")],
           f"{_names(parts)}")
    expect([p["critical"] for p in parts] == [intervals.CRITICAL, *[intervals.together(3)] * 3, intervals.CRITICAL], f"{parts}")
    expect(_names(classes.split(_suite({"a-1": {}}))) == [("all", "all")], "a suite of which nothing is known")


def test_a_policy_in_each_class(evaluation):
    """Drives count and not cases, and a class with too few of them says so."""
    import classes
    import intervals

    suite = _suite({**{f"n{k}-{i}": {"condition": "night"} for k in range(10) for i in range(3)}, **{f"d{k}-1": {"condition": "day"} for k in range(90)}})
    fails = {"n0-0": True, "n0-1": True, "n0-2": True, "n1-0": True, "n2-0": None, "n2-1": None, "n2-2": None, "d5-1": None}
    found = {part["class"]: part for part in classes.of_run(suite, _ends(suite, fails))}
    night, day, whole = found["night"], found["day"], found["all"]
    expect((night["drives"], night["cases"]) == (9, 27) and abs(night["failed"] - (1 + 1 / 3) / 9) < 1e-12, f"{night}")
    expect((day["drives"], day["cases"], day["failed"]) == (89, 89, 0.0) and abs(day["score"] - 0.9) < 1e-12, f"{day}")
    expect((whole["drives"], whole["cases"]) == (98, 116) and abs(whole["failed"] - (1 + 1 / 3) / 98) < 1e-12, f"{whole}")
    expect(night["few"] and not day["few"] and not whole["few"], "with 9 drives, nobody knows")
    seen, wide = [1.0, 1 / 3, *[0.0] * 7], intervals.together(2)
    expect(np.allclose((night["failed_low"], night["failed_high"]), intervals.of_values(seen, wide)) and
           np.allclose((whole["failed_low"], whole["failed_high"]), intervals.of_values(seen + [0.0] * 89)), f"other intervals: {night} {whole}")
    # 45 drives are enough for one interval, and too few if there is another class: then it takes 55
    alone, two = ({p["class"]: p["few"] for p in classes.of_run(few, _ends(few, {}))} for few in (
        _suite({f"n{k}-1": {"condition": "night"} for k in range(45)}),
        _suite({**{f"n{k}-1": {"condition": "night"} for k in range(45)}, **{f"d{k}-1": {"condition": "day"} for k in range(60)}})))
    expect(alone == {"all": False, "night": False} and two == {"all": False, "night": True, "day": False}, f"{alone} {two}")
    for part in found.values():
        expect(part["failed_low"] <= part["failed"] <= part["failed_high"] and part["score_low"] <= part["score"] <= part["score_high"], f"{part}")
    nobody = classes.of_run(suite, _ends(suite, {case["clip_id"]: None for case in suite["cases"]}))
    expect(all(part["drives"] == 0 and part["failed"] is part["score_high"] is None and part["few"] for part in nobody), f"{nobody}")


def test_the_results_of_policies_stand_side_by_side(evaluation):
    import classes
    import run_suite

    suite = _suite({**{f"n{k}-1": {"condition": "night"} for k in range(9)}, **{f"d{k}-1": {"condition": "day"} for k in range(90)}})
    results = [{"policy": name, "classes": classes.of_run(suite, _ends(suite, fails))} for name, fails in (
        ("careful", {}), ("a_policy_with_a_long_name", {f"n{k}-1": True for k in range(3)}))]
    lines = [line.split() for line in run_suite.table(results).splitlines()]
    expect(lines[:5] == [["drives", "careful", "a_policy_with_a_long_name"], ["all", "99", "0%", "0.900", "3%", "0.873"], ["by", "light"],
                         ["day", "90", "0%", "0.900", "0%", "0.900"], ["night", "9*", "0%", "0.900", "33%", "0.600"]], f"{lines}")
    ends = {len(line) for line in run_suite.table(results).splitlines()[:5] if not line.startswith("  by")}
    expect(len(ends) == 1, f"the columns do not end where their names do: {ends}")
    expect(len(lines) == 7 and lines[-1][:4] == ["*", "too", "few", "drives:"], f"{lines[-2:]}")


# ── what is known about a clip ───────────────────────────────────────────────────────────

def test_the_light_is_told_as_gold_tells_it(evaluation, tmp_path):
    """NVIDIA's dataset has the month and the hour in a file, any other one a time, and the measured sky comes before both."""
    pa, pq = pytest.importorskip("pyarrow"), pytest.importorskip("pyarrow.parquet")
    import classes
    from scenario import ClipInfo

    times = {"noon": ("2026-06-15T12:30:00", "Germany"), "winter": ("2026-12-15T17:30:00", "Germany"), "dusk": ("2026-12-15T16:00", "Germany"),
             "bright": ("2026-12-15T23:00:00", "Germany"), "midnight": ("2026-01-15T00:10:00", "Germany"), "day only": ("2026-06-15", "Germany"),
             "nothing": (None, None), "dark": (None, None)}
    adapter = types.SimpleNamespace(root=str(tmp_path), clip_info=lambda clip: ClipInfo(recorded_at=times[clip][0], country=times[clip][1]))
    expect(classes.conditions(adapter, times) == {"noon": "day", "winter": "night", "dusk": "dawn_dusk", "bright": "night", "midnight": "night"},
           f"{classes.conditions(adapter, times)}")
    os.makedirs(tmp_path / ".sky")
    pq.write_table(pa.table({"clip_id": ["bright", "dark", "noon"], "sky_value": [150.0, 20.0, None]}), tmp_path / ".sky" / "sky_brightness.parquet")
    expect(classes.conditions(adapter, times) == {"noon": "day", "winter": "night", "dusk": "dawn_dusk", "bright": "day", "midnight": "night",
                                                  "dark": "night"}, "the sky is not looked at")
    del adapter.root
    expect(classes.conditions(adapter, ["bright", "dark"]) == {"bright": "night"}, "an adapter without a folder")

    os.makedirs(tmp_path / "metadata")
    pq.write_table(pa.table({"clip_id": ["noon", "winter", "bright", "midnight"], "hour_of_day": [12, 17, 23, 0], "month": [6, 12, 12, 1],
                             "country": ["Germany"] * 4}), tmp_path / "metadata" / "data_collection.parquet")
    nvidia = types.SimpleNamespace(root=str(tmp_path), clip_info=lambda clip: ClipInfo())
    # In NVIDIA's dataset, midnight in January stands for no time at all
    expect(classes.conditions(nvidia, times) == {"noon": "day", "winter": "night", "bright": "day"}, f"{classes.conditions(nvidia, times)}")


def test_a_suite_keeps_what_was_known_about_its_clips(adapter):  # noqa: F811
    from scenario import ClipInfo

    import classes
    import suites

    class Dated(_Drives):
        def clip_info(self, clip_id):
            return ClipInfo(recorded_at="2026-06-15T12:00:00", country="Germany") if clip_id == "standing-01" else ClipInfo()

    release = _release({"standing-01": 11_000_000, "lead-01": None}, {"bend-01": None})
    suite = suites.build(Dated(adapter), "mine", "closed_loop_tracks", "all", release=release)
    known = {clip: {k: v for k, v in about.items() if k in classes.ASPECTS} for clip, about in suite["clips"].items()}
    expect(known == {"standing-01": {"situation": "traffic", "condition": "day", "traffic": 0.9, "perception": 0.1},
                     "lead-01": {"situation": "traffic", "traffic": 0.9, "perception": 0.1},
                     "bend-01": {"situation": None, "traffic": 0.9, "perception": 0.1}}, f"{known}")
    cases = {case["clip_id"]: {k: case[k] for k in classes.ASPECTS} for case in suites.cases_of(suite)}
    expect(cases["standing-01"] == known["standing-01"] and cases["lead-01"]["condition"] is None, f"{cases}")
    expect(_names(classes.split(suite), "position")[1:] == [
        ("situation", "traffic", 0), ("situation", "not known", 1), ("condition", "day", 0), ("condition", "not known", 3),
        ("traffic", "90-98%", 2), ("perception", "0-50%", 0)], f"{_names(classes.split(suite))}")
    plain = suites.build(adapter, "mine", "closed_loop_tracks", ["lead-01"])
    expect(set(plain["clips"]["lead-01"]) == {"drive", "situation", "content"}, "a field for what is not known")

    class Misdated(_Drives):
        def clip_info(self, clip_id):
            return ClipInfo(recorded_at="15.06.2026" if clip_id == "bend-01" else "2026-06-15")

    with pytest.raises(suites.SuiteError, match="bend-01: recorded_at is '15.06.2026', which is not a time in ISO 8601"):
        suites.build(Misdated(adapter), "mine", "closed_loop_tracks", ["lead-01", "bend-01"])


# ── from a verdict to its classes and scenes ─────────────────────────────────────────────

def test_a_verdict_says_in_which_classes_the_policies_differ(evaluation):
    import gate
    import intervals

    suite = _suite({**{f"n{k}-1": {"condition": "night"} for k in range(60)}, **{f"d{k}-1": {"condition": "day"} for k in range(130)},
                    **{f"x{k}-1": {"condition": "dawn_dusk"} for k in range(5)}, "z0-1": {}})
    old = _ends(suite, {f"d{k}-1": True for k in range(20)})
    new = _ends(suite, {**{f"d{k}-1": True for k in range(20)}, **{f"n{k}-1": True for k in range(30)}, "x1-1": None})
    whole, *parts = gate.by_class(suite, new, old, "failed", 0.10)
    result = gate.compare(new, old, "failed", 0.10)
    expect(whole["says"] == "worse" and all(whole[k] == result[k] for k in ("drives", "cases", "candidate", "baseline", "worse_by", "interval")), f"{whole}")
    expect({p["class"]: (p["drives"], p["says"]) for p in parts} == {
        "day": (130, "within the margin"), "dawn_dusk": (4, "too few drives"), "night": (60, "worse"), "not known": (1, "too few drives")}, f"{parts}")
    night = next(p for p in parts if p["class"] == "night")
    expect(night["worse_by"] == 0.5 and tuple(night["interval"]) == intervals.interval([1.0] * 30 + [0.0] * 30, intervals.together(4)), f"{night}")
    turned = {p["class"]: p["says"] for p in gate.by_class(suite, old, new, "failed", 0.10)}
    expect(turned["night"] == turned["all"] == "better" and turned["day"] == "within the margin", f"{turned}")
    # a case that the recorded driver fails counts in no class, and a class of which nothing is left says so
    without = {p["class"]: p for p in gate.by_class(suite, new, old, "failed", 0.10, frozenset({"z0-1:tracks:5000000", "n0-1:tracks:5000000"}))}
    expect(without["night"]["drives"] == 59 and without["not known"]["interval"] is None and without["not known"]["says"] == "too few drives", f"{without}")
    # with few drives, an even result is no proof of anything
    few = _suite({f"n{k}-1": {"condition": "night" if k % 2 else "day"} for k in range(60)})
    expect({p["class"]: p["says"] for p in gate.by_class(few, _ends(few, {}), _ends(few, {}), "failed", 0.10)} == {
        "all": "within the margin", "day": "too few drives", "night": "too few drives"}, "30 drives and a verdict on each")
    # Nor is it if the interval ends below the margin: of two classes, each takes 55 drives
    close = _suite({f"n{k}-1": {"condition": "night" if k % 2 else "day"} for k in range(96)})
    found = gate.by_class(close, _ends(close, {}), _ends(close, {f"n{k}-1": True for k in range(4)}), "failed", 0.10)
    expect(all(p["interval"][0] < 0 < p["interval"][1] < 0.10 for p in found) and [p["says"] for p in found] == [
        "within the margin", "too few drives", "too few drives"], f"{found}")


def test_the_scenes_behind_a_verdict(evaluation):
    """Every case that was compared, those first in which the candidate does worse, with how it ended for each of the two."""
    import gate

    suite = _suite({"a-1": {"condition": "night", "traffic": 0.99}, "b-1": {}, "c-1": {}, "d-1": {}, "e-1": {}, "f-1": {}, "g-1": {}})
    new = _ends(suite, {"d-1": True, "a-1": {2, 3}, "c-1": True, "f-1": None, "g-1": True}, seeds=4)
    old = _ends(suite, {"b-1": True, "c-1": True})
    found = gate.scenes(suite, new, old, "failed", frozenset({"g-1:tracks:5000000"}))
    expect([(s["clip_id"], s["fails"], s["worse_by"]) for s in found] == [
        ("d-1", "candidate", 1.0), ("a-1", "candidate", 0.5), ("c-1", "both", 0.0), ("e-1", "neither", 0.0), ("b-1", "baseline", -1.0)], f"{found}")
    night = found[1]
    expect(night["candidate"] == {"failed": 0.5, "score": 0.45, "seed": 2, "outcome": "collision", "partner": "car-7", "after_s": 2.5}, f"{night}")
    expect(night["baseline"] == {"failed": 0.0, "score": 0.9, "seed": 1, "outcome": "clean", "partner": None, "after_s": None}, f"{night}")
    expect((night["condition"], night["traffic"], night["perception"], night["drive_id"], night["takeover_us"]) == ("night", 0.99, None, "a", 5_000_000)
           and night["classes"] == {"situation": "not known", "condition": "night", "traffic": "98-100%", "perception": "not known"}, f"{night}")
    result = gate.compare(new, old, "failed", 0.10, frozenset({"g-1:tracks:5000000"}))
    expect(abs(sum(s["worse_by"] for s in found) / 5 - result["worse_by"]) < 1e-12 and result["cases"] == 5, "the scenes are not those of the verdict")
    lost = gate.scenes(suite, _ends(suite, {}, score=0.5), _ends(suite, {}, score=0.75), "score")
    expect({s["worse_by"] for s in lost} == {0.25} and len(lost) == 7, "a lower score is worse")


# ── the page ─────────────────────────────────────────────────────────────────────────────

CLIPS = [f"{kind}-0{k}" for kind in ("lead", "braking", "standing", "crossing", "bend") for k in (1, 2)]
CHROME = next(filter(None, map(shutil.which, ("google-chrome", "chromium", "chromium-browser", "/opt/pw-browsers/chromium"))), None)


@pytest.fixture
def decided(adapter, pretend, tmp_path, monkeypatch):  # noqa: F811
    """A gate that has gone from nothing to its page, with drives of a simulator that nobody needs to install: constant_velocity
    keeps its speed and heading, route_idm drives the recorded way."""
    import yaml

    import closed_loop
    import gate
    import suites

    release = _release({clip: None for clip in CLIPS})
    for k, clip in enumerate(release["clips"]):
        clip.update(traffic=k / 10, perception=0.99)
    release["sha256"] = suites._hash({k: v for k, v in release.items() if k != "sha256"})
    monkeypatch.setattr(suites, "FOLDER", str(tmp_path / "suites"))
    suites.save(suites.build(adapter, "ten", "closed_loop_tracks", "gold", release=release), str(tmp_path / "suites"))
    terms = {"name": "ten", "question": "Is it <b>as</b> good?", "suite": "ten", "baseline": "route_idm", "candidate": "constant_velocity",
             "measure": "auto", "margin": {"failed": 0.10, "score": 0.05}}
    folder = tmp_path / "runs" / "gates" / "ten"

    def decide(drives=None, expects=10, **other):
        (tmp_path / "ten.yaml").write_text(yaml.safe_dump({**terms, **other}))
        pretend()
        monkeypatch.setattr(closed_loop, "drives", drives or closed_loop.drives)
        with pytest.raises(SystemExit) as end:
            gate.main([str(tmp_path / "ten.yaml"), "--runs", str(tmp_path / "runs")])
        expect(end.value.code == expects, f"it ends with {end.value.code}")
        return folder
    return decide


def _data(page):
    return json.loads(re.search(r'<script type="application/json" id="data">(.*?)</script>', page.read_text(), re.S).group(1))


def test_a_verdict_comes_with_a_page_that_leads_to_its_scenes(decided, capsys):
    import provenance

    page = decided() / "scorecard.html"
    said = capsys.readouterr().out
    expect("FAIL: constant_velocity against route_idm" in said and said.rstrip().endswith(str(page)), said[-600:])
    expect(re.search(r"  by traffic\n    0-50% +5 +0\.000 +1\.000 +\+100\.0 .*too few drives\n", said) and
           re.search(r"  by perception\n    98-100% +10 +0\.200 +1\.000 +\+80\.0 .*worse\n", said), said[-1500:])
    shown, verdict = _data(page), json.loads((page.parent / "verdict.json").read_text())
    expect(shown["classes"] == verdict["classes"] and shown["result"] == verdict["result"] and shown["release"] == "2027-01", "another verdict")
    expect(shown["unknown"] == ["condition"] and [run["role"] for run in shown["runs"]] == ["recorded", "baseline", "candidate"], f"{shown['runs']}")
    expect(all(run["code_sha"] == provenance.commit() and run["finished_at"] and run["policy_title"] for run in shown["runs"]), f"{shown['runs']}")
    expect([s["episode_id"] for s in shown["scenes"]] == [s["episode_id"] for s in verdict["scenes"]] and len(shown["scenes"]) == 10, "other scenes")
    for scene in shown["scenes"]:
        for who in ("candidate", "baseline"):
            expect((page.parents[2] / scene[who]["drive"]).exists() and scene[who]["drive"].startswith(verdict["runs"][who]), f"{scene[who]}")


def test_a_scene_is_drawn_where_it_happened(decided):
    """In metres from the place where the policy took over, which looks up the page."""
    import classes
    from synthetic import SyntheticAdapter

    clips, hit = SyntheticAdapter(), 0
    for scene in _data(decided() / "scorecard.html")["scenes"]:
        g, sc = scene["drawing"], clips.load(scene["clip_id"])
        count = len(g["times"])
        expect(g["times"][0] == 0.0 and g["times"][-1] == 12.0 and count == 25 + (scene["candidate"]["after_s"] not in (None, 12.0) and scene["candidate"]["after_s"] % 0.5 != 0),
               f"{g['times']}")
        expect(g["candidate"][0] == g["baseline"][0] == [0.0, 0.0, -90.0] and len(g["candidate"]) == len(g["baseline"]) == count, f"{g['candidate'][0]}")
        # the baseline drives the recorded way, the candidate straight on, which is up
        expect(np.allclose([p[:2] for p in g["baseline"]], g["recorded"], atol=0.02), f"{scene['clip_id']}")
        expect(all(abs(x) < 0.011 and turned == -90.0 for x, _, turned in g["candidate"]) and g["candidate"][-1][1] < -30, f"{g['candidate'][-1]}")
        if scene["situation"] == "bend":
            start, end = (sc.ego_at(scene["takeover_us"] + t) for t in (0, 12_000_000))
            left = math.remainder(end.yaw - start.yaw, 2 * math.pi) > 0
            expect((g["baseline"][-1][0] < -3) == left and (g["baseline"][-1][2] < -90) == left, f"left is right: {g['baseline'][-1]}")
        expect(g["edges"] and all(-60 < x < 60 for edge in g["edges"] for x, _ in edge if scene["situation"] != "bend"), f"{len(g['edges'])} edges")
        partner = scene["candidate"]["partner"]
        if partner:
            hit += 1
            apart = apart_at_the_end(g, scene["candidate"])
            expect(apart <= 0.05, f"{scene['clip_id']}: {partner} is {apart:.2f} m away when it is hit")
            expect(scene["candidate"]["label"] == g["others"][partner]["label"] == sc.agents[partner][0].label, f"{scene['candidate']}")
    expect(hit == 6, f"{hit} of 6 hit somebody")
    expect(set(classes.ASPECTS) == {"situation", "condition", "traffic", "perception"}, "the page knows other aspects")


def test_only_who_comes_near_is_drawn(evaluation):
    """With a hundred cars around, those that nobody could reach would only make the page larger."""
    import scorecard
    from scenario import AgentBox, EgoState, Scenario

    moments = range(0, 4_500_000, 500_000)
    driven = [[t, 10.0 * t / 1e6, 0.0, 0.0] for t in moments]                       # 40 m along x
    boxes = {name: [AgentBox(t, name, x, y, 0.0, 4.5, 1.8, "automobile") for t in moments] for name, (x, y) in {
        "beside": (20.0, 59.0), "too_far": (20.0, 61.0), "behind": (-59.0, 0.0), "ahead": (99.0, 0.0), "far_ahead": (101.0, 0.0)}.items()}
    boxes["passes"] = [AgentBox(t, "passes", 20.0, 100.0 - 20.0 * t / 1e6, 0.0, 4.5, 1.8, "automobile") for t in moments]
    edges = [[(-500.0, 4.0), (-100.0, 4.0), (0.0, 4.0), (90.0, 4.0), (300.0, 4.0), (500.0, 4.0)], [(0.0, 70.0), (50.0, 70.0)]]
    sc = Scenario("clip", "mine", [EgoState(t, x, y, yaw, 10.0, 0.0) for t, x, y, yaw in driven], boxes, road_edges=edges)
    ends = {"after_s": None}
    g = scorecard.drawing(sc, {"takeover_us": 0, "candidate": ends, "baseline": ends}, {"candidate": driven, "baseline": driven}, boxes, 4.0)
    expect(set(g["others"]) == {"beside", "behind", "ahead", "passes"}, f"{sorted(g['others'])}")
    expect([bool(place) for place in g["others"]["passes"]["at"]] == [100.0 - 20.0 * t / 1e6 < 60.0 for t in moments], f"{g['others']['passes']}")
    expect(g["edges"] == [[[-4.0, 100.0], [-4.0, 0.0], [-4.0, -90.0], [-4.0, -300.0]]], f"of the edges only the part along the way: {g['edges']}")


def test_whoever_stops_early_does_not_stop_the_others(decided):
    """A policy that gives no answer ends its drive after two seconds. The other one drives on, and so does everybody else."""
    whole, short = fake_drives(), fake_drives(faults=frozenset({"braking-01:tracks:5000000"}))
    page = decided(lambda *a, policy, **how: (short if policy == "constant_velocity" else whole)(*a, policy=policy, **how)) / "scorecard.html"
    scene = next(s for s in _data(page)["scenes"] if s["clip_id"] == "braking-01")
    expect(scene["candidate"]["outcome"] == "policy-fault" and scene["candidate"]["after_s"] == 1.9, f"{scene['candidate']}")
    g = scene["drawing"]
    k, lead = g["times"].index(1.9), g["others"]["lead"]["at"]
    expect(len(g["times"]) == 26 and all(p == g["candidate"][k] for p in g["candidate"][k:]), f"it goes on: {g['candidate'][k:]}")
    expect(all(lead) and all(b[1] < a[1] for a, b in zip(lead[:k + 4], lead[1:k + 4])), f"the car ahead stops as well: {lead}")
    expect(g["baseline"][-1][1] < g["baseline"][k][1] - 10, "the other policy stops as well")


def test_a_gate_that_was_stopped_has_a_page_that_says_why(decided):
    page = decided(fake_drives(faults=frozenset({"braking-01:tracks:5000000"})), expects=12) / "scorecard.html"
    shown = _data(page)
    expect(shown["verdict"] == "stopped" and "the recorded driver fails in 1 of 10 cases" in shown["why"], f"{shown['why']}")
    expect(not shown["scenes"] and not shown["classes"] and shown["result"] is shown["measure"] is None, "it says more")


def test_what_is_gone_is_not_drawn_and_the_page_says_so(decided, tmp_path, monkeypatch):
    import scorecard

    folder, runs = decided(), tmp_path / "runs"

    def scenes(**how):
        scorecard.write(str(folder), str(runs), **how)
        return _data(folder / "scorecard.html")["scenes"]

    def gone(*what):
        raise FileNotFoundError("no such folder")

    expect(all(s["drawing"] and "no_drawing" not in s for s in scenes()), "all are drawn")
    few = scenes(drawings=3)
    expect([bool(s.get("drawing")) for s in few] == [True] * 3 + [False] * 7 and "Only 3 scenes are drawn" in few[3]["no_drawing"], f"{few[3]}")
    with monkeypatch.context() as without:
        without.setattr(scorecard, "get_adapter", gone)
        expect({s["no_drawing"] for s in scenes()} == {"The dataset cannot be read. FileNotFoundError: no such folder"}, "without the dataset")
    candidate = json.loads((folder / "verdict.json").read_text())["runs"]["candidate"]
    lost = runs / candidate / scenes()[0]["candidate"]["drive"].split("/", 1)[1]
    lost.write_bytes(b"nothing")
    other = runs / scenes()[0]["baseline"]["drive"]
    other.unlink()
    found = scenes()
    expect(found[0]["no_drawing"].startswith("It cannot be drawn. ") and all(s.get("drawing") for s in found[1:]), f"{found[0]}")
    shutil.rmtree(runs / candidate)
    found = scenes()
    expect({s["no_drawing"] for s in found} == {f"It cannot be drawn without the files of {candidate}"} and len(found) == 10
           and found[0]["candidate"]["outcome"] == "off-road", f"{found[0]}")


def test_a_verdict_stands_without_its_page(decided, monkeypatch, capsys):
    import gate
    import scorecard

    def fails(*what):
        raise KeyError("outcome")
    monkeypatch.setattr(scorecard, "write", fails)
    decided(expects=10)
    said = capsys.readouterr()
    expect("FAIL: constant_velocity" in said.out and "there is no scorecard: KeyError: 'outcome'" in said.err, said.err)
    monkeypatch.undo()
    with pytest.raises(SystemExit, match="there is no verdict in .*nobody: run gate.py nobody first"):
        scorecard.main(["nobody"])
    expect(gate.EXIT["fail"] == 10, "the exit code of a fail")


def test_an_older_verdict_gets_its_page_from_the_gate(decided, tmp_path):
    """One that was given before there were classes. Judging the same runs once more is no other try."""
    import scorecard

    folder, runs = decided(), str(tmp_path / "runs")
    page, verdict = folder / "scorecard.html", json.loads((folder / "verdict.json").read_text())
    page.unlink()
    (folder / "verdict.json").write_text(json.dumps({k: v for k, v in verdict.items() if k not in ("classes", "scenes")}))
    with pytest.raises(SystemExit, match=f"the verdict in .* is older than the scorecard: run gate.py {folder.name} again"):
        scorecard.main([folder.name, "--runs", runs])
    expect(not page.exists(), "a page without classes")
    expect(decided() == folder and _data(page)["earlier"] == [] and len(_data(page)["scenes"]) == 10, f"{_data(page)['earlier']}")
    page.unlink()
    scorecard.main([folder.name, "--runs", runs])
    expect(len(_data(page)["scenes"]) == 10, "no page")


def _in_a_browser(page, actions, tmp_path):
    """Open the page, and return what `actions` (JavaScript) returns after it, and every error that a script has made."""
    text, copy = page.read_text(), tmp_path / "opened.html"
    first = "<script>window.wrong = []; addEventListener('error', event => wrong.push(event.message));</script>"
    last = """<script>
        const pause = ms => new Promise(done => setTimeout(done, ms)), $ = what => [...document.querySelectorAll(what)];
        (async () => { %s })().catch(error => wrong.push(String(error))).then(seen => {
            document.body.replaceChildren(Object.assign(document.createElement("pre"), {id: "seen", textContent: JSON.stringify({seen, wrong})}));
        });
    </script>""" % actions
    copy.write_text(text.replace("<head>", "<head>" + first, 1).replace("</body>", last + "</body>", 1))
    quiet = ["--disable-background-networking", "--disable-component-update", "--disable-sync", "--no-first-run", "--disable-gpu", "--no-sandbox"]
    out = subprocess.run([CHROME, "--headless", *quiet, f"--user-data-dir={tmp_path / 'browser'}", "--virtual-time-budget=20000", "--dump-dom",
                          copy.as_uri()], capture_output=True, text=True, timeout=100)
    found = re.search(r'<pre id="seen">(.*?)</pre>', out.stdout, re.S)
    expect(found, f"the browser says nothing: {out.returncode} {out.stderr[-1500:]}")
    told = json.loads(html.unescape(found.group(1)))
    expect(not told["wrong"], f"{told['wrong']}")
    return told["seen"]


needs_a_browser = pytest.mark.skipif(not CHROME, reason="there is no browser here: neither google-chrome nor chromium")


PLOT = """
        const across = (node, name) => parseFloat(node.getAttribute(name)), marks = $(".classes tbody tr:not(.group)").map(row => {
            const line = [...row.querySelectorAll("svg line")].pop(), circle = row.querySelector("svg circle");
            return [across(line, "x1"), across(circle, "cx"), across(line, "x2"), circle.getAttribute("fill")];
        });
        const boxes = Object.fromEntries($(".view svg rect").map(box => [box.getAttribute("fill"), box.getAttribute("transform")]));
        const legend = $(".view .legend > span").map(key => [key.textContent, key.firstChild.style.background]);
        const allowed = $(".classes tbody svg line[stroke-dasharray]").map(line => across(line, "x1"));
        const values = $(".classes tbody tr:not(.group)").map(row => [...row.cells].slice(1, 4).map(cell => parseFloat(cell.textContent)));
"""


def _plotted(page, seen):
    """Is each class where it belongs on the axis? To the right of the middle the candidate is worse."""
    shown = _data(page)
    colors = {"worse": "var(--bad)", "better": "var(--good)"}
    for part, (low, middle, high, color) in zip(shown["classes"], seen["marks"], strict=True):
        there = [50 + 50 * share for share in (part["interval"][0], part["worse_by"], part["interval"][1])]     # the axis ends at 100 points
        expect(np.allclose((low, middle, high), there, atol=1e-6) and color == colors.get(part["says"], "var(--neutral)"), f"{part}: {low} {middle} {high} {color}")
    there = [(part["drives"], part["candidate"], part["baseline"]) for part in shown["classes"]]
    expect(shown["measure"] == "score" and np.allclose(seen["values"], there, atol=6e-4), f"{seen['values']}, not {there}")
    expect(np.allclose(seen["allowed"], 50 + 50 * shown["result"]["margin"]) and len(seen["allowed"]) == len(shown["classes"]), f"the margin is at {seen['allowed']}")
    # and are the two vehicles where they are at this moment, in the colours of the legend?
    scene = next(s for s in shown["scenes"] if s["clip_id"] == seen["clip"])
    g, k = scene["drawing"], scene["drawing"]["times"].index(float(seen["clock"].split()[0]))
    for who in ("candidate", "baseline"):
        after = scene[who]["after_s"]
        x, y, turned = g[who][k if after is None else min(k, g["times"].index(after))]
        there = [float(n) for n in re.findall(r"-?[\d.]+", seen["boxes"][f"var(--{who})"])]
        expect(np.allclose(there, (x, y, turned)), f"{who} at {there}, not at {x}, {y}, {turned}")
        expect([shown[who]["policy"], f"var(--{who})"] in seen["legend"], f"{seen['legend']}")


@needs_a_browser
def test_a_reader_gets_from_the_verdict_to_a_scene(decided, tmp_path):
    page = decided() / "scorecard.html"
    seen = _in_a_browser(page, """
        const rows = () => $(".list tbody tr").map(row => row.cells[0].textContent), text = what => $(what).map(node => node.textContent);
        const seen = {verdict: text(".verdict")[0].trim(), title: text("h1")[0], question: text("main > p.quiet")[0], classes: text(".classes tbody tr:not(.group) td:first-child"),
                      says: text(".classes tbody tr:not(.group) td:last-child"), groups: text(".classes .group b"), all: rows(), first: text(".view h2")[0]};
        $(".classes button.link").find(button => button.textContent === "crossing").click();
        seen.crossing = rows();
        $(".filters button").find(button => button.textContent.startsWith("nobody fails")).click();
        seen.nobody = rows();
        $(".filters button")[0].click();
        $(".list button.link")[1].click();
        seen.chosen = [text(".view h2")[0], text(".view .player span")[0], $(".view circle").length, text(".view svg title")];
        %s
        Object.assign(seen, {marks, allowed, values, boxes, legend, clip: text(".view h2")[0], clock: text(".view .player span")[0]});
        const slider = $(".view input")[0], moved = [];
        $(".view .player button")[0].click();
        for (let k = 0; k < 3; k++) { moved.push(Number(slider.value)); await pause(260); }
        await pause(8000);
        seen.played = [moved, text(".view .player span")[0], text(".view .player button")[0]];
        slider.value = 0; slider.dispatchEvent(new Event("input"));
        seen.start = [text(".view .player span")[0], $(".view circle").length];
        $(".view .player button")[2].click();
        seen.follow = [text(".view .player span")[0], $(".view .player button").map(button => button.getAttribute("aria-pressed"))];
        $(".classes tbody tr")[2].dispatchEvent(new PointerEvent("pointermove", {clientX: 9, clientY: 9}));
        seen.tip = [$(".tip")[0].hidden, $(".tip")[0].innerText];
        return seen;
    """ % PLOT, tmp_path)
    _plotted(page, seen)
    expect((seen["verdict"], seen["title"], seen["question"]) == ("✕ fail", "constant_velocity against route_idm", "Is it <b>as</b> good?"), f"{seen}")
    expect(seen["classes"] == ["all", "bend", "braking", "crossing", "lead", "standing", "0-50%", "50-90%", "90-98%", "98-100%"], f"{seen['classes']}")
    expect(seen["says"] == ["✕ worse", *["? too few drives"] * 8, "✕ worse"] and seen["groups"] == ["situation", "traffic", "perception"], f"{seen['says']}")
    expect(sorted(seen["all"]) == sorted(CLIPS) and seen["first"] == seen["all"][0] and seen["all"][-2:] == ["lead-01", "lead-02"], f"{seen['all']}")
    expect(sorted(seen["crossing"]) == ["crossing-01", "crossing-02"] and seen["nobody"] == [], f"{seen['crossing']} {seen['nobody']}")
    scene = next(s for s in _data(page)["scenes"] if s["clip_id"] == seen["chosen"][0])
    after = f"{scene['candidate']['after_s']:.1f} s"
    expect(scene["situation"] == "crossing" and seen["chosen"][1:3] == [after, 1] and f"crossing, {scene['candidate']['label']}" in seen["chosen"][3], f"{seen['chosen']}")
    expect(seen["played"] == [[0, 1, 2], after, "play"], f"it plays up to the collision: {seen['played']}")
    expect(seen["start"] == ["0.0 s", 0] and seen["follow"][0] == "12.0 s" and seen["follow"][1][1:] == ["false", "true"], f"{seen['start']} {seen['follow']}")
    expect(not seen["tip"][0] and "situation: bend, 2 drives" in seen["tip"][1], f"{seen['tip']}")


@needs_a_browser
def test_a_better_candidate_stands_on_the_other_side(decided, tmp_path):
    """Scores this time, which are no shares. Where only the baseline fails, the page shows how it does."""
    page = decided(expects=11, baseline="constant_velocity", candidate="route_idm", measure="score") / "scorecard.html"
    seen = _in_a_browser(page, """
        const text = what => $(what).map(node => node.textContent);
        $(".list button.link").pop().click();
        %s
        return {marks, allowed, values, boxes, legend, clip: text(".view h2")[0], clock: text(".view .player span")[0], follows: $(".view .player button").map(button => button.getAttribute("aria-pressed")),
                says: text(".classes tbody tr:not(.group) td:last-child"), facts: text(".facts .big"), first: $(".classes tbody tr")[0].innerText, groups: text(".filters button")};
    """ % PLOT, tmp_path)
    _plotted(page, seen)
    shown = _data(page)
    scene, (new, old) = shown["scenes"][0], (shown["result"][who] for who in ("candidate", "baseline"))
    expect(shown["measure"] == "score" and seen["facts"][:2] == [f"{new:.3f}", f"{old:.3f}"] and f"{new:.3f}" in seen["first"], f"{seen['facts']} {seen['first']}")
    expect(seen["says"][0] == "✓ better" and "✕ worse" not in seen["says"] and seen["groups"][3] == "only constant_velocity fails (8)", f"{seen['says']} {seen['groups']}")
    scene = next(s for s in shown["scenes"] if s["clip_id"] == seen["clip"])
    expect(scene["fails"] == "baseline" and seen["clock"] == f"{scene['baseline']['after_s'] or 12.0:.1f} s" and seen["follows"][1:] == ["false", "true"],
           f"{scene['fails']} {seen['clock']} {seen['follows']}")


@needs_a_browser
def test_a_page_tells_when_the_code_was_not_that_of_the_commit(decided, tmp_path):
    import scorecard

    folder = decided()
    for record, sha in zip((tmp_path / "runs").glob("*/run.json"), ("0123456789abcdef", "0123456789abcdef-dirty", None)):
        record.write_text(json.dumps({**json.loads(record.read_text()), "code_sha": sha}))
    scorecard.write(str(folder), str(tmp_path / "runs"))
    seen = _in_a_browser(folder / "scorecard.html", "return $('section:last-of-type tbody td:nth-child(3)').map(node => node.textContent)", tmp_path)
    expect(sorted(seen) == ["", "0123456789", "0123456789, with changes"], f"{seen}")


@needs_a_browser
def test_a_page_shows_text_as_text_and_no_result_as_none(decided, tmp_path):
    """Remarks and reasons come from anywhere: from a policy, or from a file."""
    import registry
    import scorecard

    folder, evil = decided(), "</title></script><script>wrong.push('it runs')</script><img src=x onerror=\"wrong.push('it runs')\">"
    verdict = json.loads((folder / "verdict.json").read_text())
    before = {"verdict": "fail", "finished_at": "2026-12-01T10:11:12Z", "result": {**verdict["result"], "candidate": 0.4}}
    first, *others = verdict["scenes"]
    first = {**first, "condition": "dawn_dusk", "candidate": {**first["candidate"], "failed": 0.5}}
    for change in ({"remarks": [evil], "why": evil, "gate": evil, "earlier": [before], "scenes": [first, *others]},
                   {"result": None, "classes": [], "scenes": [], "verdict": "stopped", "why": evil},
                   {"result": {**verdict["result"], "cases": 0, "drives": 0, "interval": None, "worse_by": None, "candidate": None, "baseline": None},
                    "classes": [{**part, "drives": 0, "cases": 0, "interval": None, "worse_by": None, "candidate": None, "baseline": None,
                                 "says": "too few drives"} for part in verdict["classes"]], "scenes": [], "verdict": "inconclusive"}):
        (folder / "verdict.json").write_text(json.dumps({**verdict, **change}))
        scorecard.write(str(folder), str(tmp_path / "runs"))
        seen = _in_a_browser(folder / "scorecard.html", "return [document.body.innerText, document.title, $('img').length]", tmp_path)
        expect((evil in seen[0]) == ("why" in change) and seen[2] == 0 and "undefined" not in seen[0] and "NaN" not in seen[0] and "null" not in seen[0],
               f"{seen[0][:1500]}")
        expect(seen[1] == f"{change.get('gate', 'ten')}: constant_velocity against route_idm", seen[1])
        expect(f"Licence: {registry.dataset('synthetic')['licence']['name']}." in seen[0], seen[0][-600:])
        expect(all((words in seen[0]) == ("earlier" in change) for words in ("dawn or dusk", " in 50% of the seeds")), seen[0][:3000])
        expect(("This gate has judged 1 other version(s) before: fail on 2026-12-01 10:11 UTC (0.400)" in seen[0]) == ("earlier" in change), seen[0][-900:])
