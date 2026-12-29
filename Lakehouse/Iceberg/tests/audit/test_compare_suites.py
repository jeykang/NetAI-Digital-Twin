"""Is one suite harder than another? How often the answer is wrong, and that nothing about it can be chosen afterwards."""
import functools
import json
import math
import os
import re
from statistics import NormalDist

import pytest

from .contracts import LAKEHOUSE, expect
from .test_gate import Runs, _chances, _rows
from .test_run_suite import apart_at_the_end, fake_drives, pretend  # noqa: F401  pretend is a fixture
from .test_scorecard import _data, _ends, _in_a_browser, _names, _suite, needs_a_browser
from .test_suites import _Drives, _release, adapter  # noqa: F401  a fixture, too

np = pytest.importorskip("numpy")
pytest.importorskip("grpc")
pytest.importorskip("yaml")


# ── how often is it wrong ────────────────────────────────────────────────────────────────

def _of_share(failed, n, c, usual=True):
    """The interval of a share: Wilson's, or the usual one wherever that is wider."""
    p = failed / n
    middle, reach = (p + c * c / (2 * n)) / (1 + c * c / n), c / (1 + c * c / n) * math.sqrt(p * (1 - p) / n + c * c / (4 * n * n))
    wider = c * math.sqrt(p * (1 - p) / n) if usual else 0.0
    return max(0.0, min(middle - reach, p - wider)), min(1.0, max(middle + reach, p + wider))


def _shares(monkeypatch, usual=True):
    """Drives that fail or do not have a formula for the interval of each group, which is quicker than the search in of_values."""
    import intervals

    known = functools.lru_cache(None)(_of_share)
    monkeypatch.setattr(intervals, "of_values", lambda values, critical: known(int(np.sum(values)), len(values), critical, usual))


def _all_ends(n, m, critical):
    """(lower, upper) end of the difference for i failures in n drives (rows) and j failures in m others (columns)."""
    import intervals

    ours, theirs = ([np.repeat([1.0, 0.0], [k, size - k]) for k in range(size + 1)] for size in (n, m))
    ends = np.array([[intervals.between(a, b, critical) for b in theirs] for a in ours])
    return ends[..., 0], ends[..., 1]


def _binomial(n, share):
    """How likely it is that 0, 1, ... n of n drives fail."""
    k = np.arange(n + 1)
    if share in (0, 1):
        return (k == n * share).astype(float)
    ways = math.lgamma(n + 1) - np.array([math.lgamma(i + 1) + math.lgamma(n - i + 1) for i in k])
    return np.exp(ways + k * math.log(share) + (n - k) * math.log(1 - share))


SHARES = [0.0, 0.002, 0.005, *np.arange(0.01, 1.0, 0.01), 1.0]


def test_the_interval_of_a_share_has_a_formula(evaluation):
    """Which the following tests may therefore use."""
    import intervals

    for n in (5, 30):
        for critical in (intervals.CRITICAL, intervals.together(5)):
            for failed in range(n + 1):
                found = intervals.of_values([1.0] * failed + [0.0] * (n - failed), critical)
                expect(np.allclose(found, _of_share(failed, n, critical), atol=1e-8), f"{failed} of {n}: {found}")


def test_two_shares_are_compared_by_newcombes_method(evaluation, monkeypatch):
    """With Wilson's interval alone for each share. The numbers are those of statsmodels 0.15.0:
    confint_proportions_2indep(..., method="newcomb", compare="diff", correction=False)."""
    import intervals

    _shares(monkeypatch, usual=False)
    for a, n, b, m, there in ((56, 70, 48, 80, (0.0524, 0.3339)), (9, 10, 3, 10, (0.1705, 0.8090)), (6, 7, 2, 7, (0.0582, 0.8062)),
                              (5, 56, 0, 29, (-0.0381, 0.1926)), (0, 10, 0, 20, (-0.1611, 0.2775)), (0, 10, 0, 10, (-0.2775, 0.2775)),
                              (10, 10, 0, 20, (0.6791, 1.0)), (10, 10, 0, 10, (0.6075, 1.0))):
        found = intervals.between([1.0] * a + [0.0] * (n - a), [1.0] * b + [0.0] * (m - b), NormalDist().inv_cdf(0.975))
        expect(np.allclose(found, there, atol=5.1e-5), f"{a} of {n} and {b} of {m}: {found}, not {there}")


@pytest.mark.parametrize("n,m", [(30, 30), (30, 60), (60, 30), (30, 230), (230, 30), (100, 100), (230, 230)])
def test_the_answer_is_wrong_in_at_most_one_of_forty_cases(evaluation, monkeypatch, n, m):
    """Exactly, not by drawing numbers, for drives that fail or do not: a suite that is harder by exactly the margin is called not harder,
    or one that is just as hard is called harder."""
    import intervals

    expect(min(n, m) >= intervals.FEWEST_OF_TWO, "there is no answer for so few drives")
    _shares(monkeypatch)
    low, high = _all_ends(n, m, intervals.CRITICAL)
    alike = max(float(_binomial(n, p) @ (low > 0) @ _binomial(m, p)) for p in SHARES)
    missed = {margin: max(float(_binomial(n, p + margin) @ (high <= margin) @ _binomial(m, p)) for p in SHARES if p + margin <= 1)
              for margin in (0.03, 0.05, 0.10, 0.20)}
    expect(max(alike, *missed.values()) <= 0.025, f"called harder: {alike}, called not harder: {missed}")
    expect(max(alike, *missed.values()) >= 0.012, f"far stricter than it says: {alike} {missed}")


@pytest.mark.parametrize("ours,theirs,margin", [        # (drives, their three values, the share of each)
    ((30, (0.042, 0.113, 0.953), (0.029, 0.375, 0.596)), 3000, 0.0),
    ((30, (0.0, 0.078, 1.0), (0.029, 0.375, 0.596)), 300, 0.10),
    ((42, (0.012, 0.545, 1.0), (0.5, 0.0, 0.5)), (42, (0.034, 0.5, 1.0), (0.615, 0.0, 0.385)), 0.10)])
def test_nor_is_it_with_scores_of_any_shape(evaluation, ours, theirs, margin):
    """The worst that a search found. Where the control is only a number of drives, all of them have the same score."""
    import intervals

    def groups(n, values, shares):
        return [(np.repeat(values, [i, n - i - j, j]), chance) for i, j, chance in _chances(n, shares[0], shares[2])]

    mean = float(np.dot(ours[1], ours[2]))
    if isinstance(theirs, int):
        others = [(np.full(theirs, mean - margin), 1.0)]
    else:
        others = groups(*theirs)
        margin = mean - float(np.dot(theirs[1], theirs[2]))
    own, of_values = groups(*ours), functools.lru_cache(None)(intervals.of_values)
    with pytest.MonkeyPatch.context() as m:                     # each group meets many others, and its interval stays the same
        m.setattr(intervals, "of_values", lambda values, critical: of_values(tuple(values), critical))
        # an interval whose middle lies above the margin does not end below it
        wrong = sum(chance * other for a, chance in own for b, other in others
                    if a.mean() - b.mean() < margin and intervals.between(a, b)[1] <= margin)
    expect(0.015 <= wrong <= 0.025, f"{wrong}")


def test_the_interval_treats_both_suites_alike(evaluation):
    import intervals

    rng = np.random.default_rng(11)
    for _ in range(25):
        a, b = (np.where(rng.random(n) < rng.random(), rng.random(n), float(rng.integers(0, 2))) for n in rng.integers(5, 120, 2))
        (low, high), (back_low, back_high) = intervals.between(a, b), intervals.between(b, a)
        expect(-1 <= low <= a.mean() - b.mean() <= high <= 1, f"{low} {a.mean() - b.mean()} {high}")
        expect(np.allclose((low, high), (-back_high, -back_low), atol=1e-9), f"{low} {high}, and the other way round {back_low} {back_high}")
        wide = intervals.between(a, b, intervals.together(10))
        expect(wide[0] < low or low == -1, f"{wide} {low}")
        expect(wide[1] > high or high == 1, f"{wide} {high}")
    # Without a single failure in either, the usual interval would say that there is no difference at all
    expect(np.allclose(intervals.between(np.zeros(30), np.zeros(30)), (-0.1335, 0.1335), atol=1e-4), "nothing seen, so nothing there")


@pytest.mark.parametrize("count,drives,control", [(2, 12, 30), (3, 12, 300), (5, 12, 60), (10, 12, 300), (17, 12, 60), (5, 40, 230)])
def test_in_a_table_of_classes_hardly_one_looks_harder_or_easier_by_luck(evaluation, monkeypatch, count, drives, control):
    """Exactly, for classes that are all as hard as the control, which is the same for all of them. At most one table in twenty may be wrong."""
    import compare_suites
    import intervals

    expect(drives >= compare_suites.FEWEST_IN_CLASS, "nothing is said about so few drives")
    _shares(monkeypatch)

    def tables(critical):
        low, high = _all_ends(drives, control, critical)
        return max(float((1 - (1 - _binomial(drives, p) @ ((low > 0) | (high < 0))) ** count) @ _binomial(control, p)) for p in SHARES)

    expect(tables(intervals.together(count)) <= 0.05, f"{tables(intervals.together(count))}")
    expect(count < 10 or tables(intervals.CRITICAL) > 0.10, "nothing has to be done about many classes?")


def test_nor_does_it_with_scores(evaluation):
    """The worst that a search found for two classes of 12 drives. A table is wrong if one of them is, so in at most twice as many cases."""
    import compare_suites
    import intervals

    n, values, shares, critical = compare_suites.FEWEST_IN_CLASS, (0.0, 0.7741, 0.9549), (0.34, 0.625, 0.035), intervals.together(2)
    control = np.full(3000, np.dot(values, shares))
    wrong = 0.0
    for i, j, chance in _chances(n, shares[0], shares[2]):
        low, high = intervals.between(np.repeat(values, [i, n - i - j, j]), control, critical)
        wrong += chance * (low > 0 or high < 0)
    expect(0.03 <= 2 * wrong <= 0.05, f"{2 * wrong}")


def test_the_readme_says_how_many_drives_it_takes(evaluation):
    """Its table: the smallest difference that is found in 4 of 5 tries, and how often two equally hard suites are called not harder."""
    import intervals

    readme = (LAKEHOUSE / "evaluation/README.md").read_text(encoding="utf-8")
    table = re.findall(r"^\| ([\d,]+) \| (\d+) / (\d+) points \| (\d+)% / (\d+)%", readme, re.M)
    expect([row[0] for row in table] == ["60", "100", "150", "230", "400", "940", "3,000"], f"{table}")
    for drives, *printed in table:
        n = int(drives.replace(",", ""))
        share = np.arange(n + 1) / n
        lower, upper = np.array([_of_share(k, n, intervals.CRITICAL) for k in range(n + 1)]).T
        difference, below, above = share[:, None] - share, share - lower, upper - share
        low, high = difference - np.hypot(below[:, None], above), difference + np.hypot(above[:, None], below)
        for i, j in ((n // 2, n // 3), (0, n // 10)):           # the same as in between(), only for all of them at once
            ends = intervals.between(np.arange(n) < i, np.arange(n) < j)
            expect(np.allclose((low[i, j], high[i, j]), ends, atol=1e-6), f"{i} and {j} of {n}: {ends}")
        found = []
        for often in (0.10, 0.50):
            control, least, enough = _binomial(n, often), 0.0, 1 - often
            for _ in range(12):
                middle = (least + enough) / 2
                least, enough = (least, middle) if _binomial(n, often + middle) @ (low > 0) @ control >= 0.8 else (middle, enough)
            found.append(100 * enough)
        found += [100 * float(_binomial(n, often) @ ((high <= 0.10) & (low <= 0)) @ _binomial(n, often)) for often in (0.10, 0.50)]
        expect(np.allclose(found, [float(x) for x in printed], atol=0.55), f"{n} drives: {found}, and it says {printed}")


# ── from rows to a verdict ───────────────────────────────────────────────────────────────

def _of(failed, drives, **how):
    """The rows of a policy that fails in so many of so many drives."""
    return _rows([k < failed for k in range(drives)], **how)


def _asked(suite, control, margin=0.10, **how):
    import compare_suites

    return compare_suites.compare(_of(*suite), _of(*control), "failed", margin, **how)


def test_the_answers(evaluation):
    import compare_suites
    import intervals

    harder = _asked((60, 100), (30, 120))
    expect(harder["verdict"] == "harder" and (harder["suite"], harder["control"], harder["harder_by"]) == (0.6, 0.25, 0.35), f"{harder}")
    expect(tuple(harder["interval"]) == intervals.between([1.0] * 60 + [0.0] * 40, [1.0] * 30 + [0.0] * 90), f"{harder}")
    expect(harder["why"] == f"it is harder, by at least {100 * harder['interval'][0]:.1f} points" and 0.2 < harder["interval"][0], f"{harder}")
    expect([harder[k] for k in ("drives", "cases", "left_out", "control_drives", "control_cases", "control_left_out", "margin", "measure")]
           == [100, 100, 0, 120, 120, 0, 0.10, "failed"], f"{harder}")
    # harder is harder, even within the margin. The reader gets to know both
    slightly = _asked((120, 1500), (45, 1500))
    expect(slightly["verdict"] == "harder" and 0 < slightly["interval"][0] < slightly["interval"][1] < 0.10 and re.fullmatch(
        r"it is harder, by at least \d\.\d points and at most \d\.\d points, and up to 10\.0 points were to count as equally hard", slightly["why"]), f"{slightly}")
    alike = _asked((30, 300), (30, 300))
    expect(alike["verdict"] == "not harder" and alike["harder_by"] == 0 and alike["interval"][0] < 0 < alike["interval"][1] < 0.10, f"{alike}")
    expect(alike["why"] == f"it is at most {100 * alike['interval'][1]:.1f} points harder, and up to 10.0 points count as equally hard", alike["why"])
    hardly = _asked((28, 300), (30, 300))                       # easier by a little, which proves nothing
    expect(hardly["harder_by"] < 0 < hardly["interval"][1] and hardly["verdict"] == "not harder" and hardly["why"].startswith("it is at most "), f"{hardly}")
    easier = _asked((30, 120), (60, 100))
    expect(easier["verdict"] == "not harder" and easier["why"] == f"it is easier, by at least {-100 * easier['interval'][1]:.1f} points", f"{easier}")
    expect(np.allclose(easier["interval"], [-end for end in reversed(harder["interval"])]), "the other way round, it is another difference")
    for suite, control in (((29, 29), (0, 500)), ((500, 500), (0, 29))):
        few = _asked(suite, control)
        expect(few["verdict"] == "inconclusive" and few["interval"][0] > 0 and few["why"] == "29 drives are too few: an answer takes 30 in each of the two suites",
               f"{few}")
    for new, old, where in (([], _of(1, 40), "the suite"), (_of(1, 40), _rows([None] * 40), "the control"), ([], [], "the suite and in the control")):
        nobody = compare_suites.compare(new, old, "failed", 0.10)
        expect((nobody["verdict"], nobody["why"], nobody["interval"]) == ("inconclusive", f"there is no case that could be judged in {where}", None), f"{nobody}")


@pytest.mark.parametrize("suite,control,margin", [((20, 60), (14, 60), 0.15), ((20, 60), (14, 60), 0.05), ((15, 60), (15, 60), 0.10),
                                                  ((30, 100), (24, 80), 0.10), ((9, 60), (12, 60), 0.05)])
def test_who_gets_no_answer_learns_what_it_takes(evaluation, suite, control, margin):
    """So many times the drives, with the same shares, and there is an answer. With a fifth less there is none."""
    found = _asked(suite, control, margin)
    expect(found["verdict"] == "inconclusive", f"test setup: {found}")
    low, high = found["interval"]
    expect(f"it could be {100 * high:.1f} points harder or {-100 * low:.1f} points easier. " in found["why"], found["why"])
    times = float(re.search(r"about ([\d.]+) times as many drives in both suites are enough", found["why"]).group(1))
    more, less = (_asked(*(tuple(round(k * share * times) for k in group) for group in (suite, control)), margin) for share in (1.1, 0.8))
    expect(times > 1 and more["verdict"] != "inconclusive" and less["verdict"] == "inconclusive", f"{times} times: {more['why']}, {less['why']}")


def test_a_lower_score_is_harder(evaluation):
    import compare_suites

    high, low = (_rows([False] * 100, score=lambda f, k, s=s: s + 0.02 * (k % 2)) for s in (0.90, 0.80))
    harder, easier = (compare_suites.compare(a, b, "score", 0.05) for a, b in ((low, high), (high, low)))
    expect(harder["verdict"] == "harder" and abs(harder["harder_by"] - 0.10) < 1e-9 and harder["suite"] < harder["control"], f"{harder}")
    expect(0 < harder["interval"][0] < 0.10 < harder["interval"][1], f"{harder}")
    expect(easier["verdict"] == "not harder" and easier["why"].startswith("it is easier") and easier["interval"][1] < 0, f"{easier}")
    expect(compare_suites.compare(low, high, "failed", 0.10)["harder_by"] == 0, "the measure makes no difference")


def test_drives_count_and_not_clips_or_seeds(evaluation):
    """Five clips of each drive with the same end say no more than one of them."""
    import compare_suites

    once = _asked((20, 60), (10, 80))
    five = compare_suites.compare(_rows([k // 5 < 20 for k in range(300)], drive=lambda k: f"d{k // 5}"), _of(10, 80), "failed", 0.10)
    seeds = compare_suites.compare(_of(20, 60, seeds=4), _of(10, 80), "failed", 0.10)
    for other in (five, seeds):
        expect(all(other[k] == once[k] for k in ("drives", "suite", "harder_by", "interval")), f"{once} {other}")
    expect((once["cases"], five["cases"], five["drives"], five["control_cases"]) == (60, 300, 60, 80), f"{five}")


def test_cases_by_which_nobody_is_judged_count_in_neither(evaluation):
    import compare_suites

    ours, theirs = ([k < 20 for k in range(60)] for _ in range(2))
    ours[59], theirs[0] = None, None                            # the second one is a failure less
    found = compare_suites.compare(_rows(ours), [{**row, "episode_id": f"c{k}"} for k, row in enumerate(_rows(theirs))], "failed", 0.10,
                                   frozenset({"e0", "e1", "c2", "c58"}))
    expect((found["cases"], found["left_out"], found["control_cases"], found["control_left_out"]) == (57, 2, 57, 2), f"{found}")
    expect((found["suite"], found["control"]) == (18 / 57, 18 / 57), f"{found}")


def test_each_class_of_the_suite_is_set_against_the_whole_control(evaluation):
    import compare_suites
    import intervals

    suite = _suite({**{f"n{k}-1": {"condition": "night"} for k in range(40)}, **{f"d{k}-1": {"condition": "day"} for k in range(300)},
                    **{f"t{k}-1": {"condition": "dawn_dusk"} for k in range(40)}, **{f"x{k}-1": {} for k in range(12)}})
    control = _suite({f"c{k}-1": {"condition": "night"} for k in range(300)})
    failing = {**{f"n{k}-1": True for k in range(30)}, **{f"d{k}-1": True for k in range(90)}, **{f"x{k}-1": True for k in range(11)}, "x11-1": None}
    on_suite, on_control = _ends(suite, failing), _ends(control, {f"c{k}-1": True for k in range(90)})
    whole, *parts = compare_suites.by_class(suite, on_suite, on_control, "failed", 0.15)
    result = compare_suites.compare(on_suite, on_control, "failed", 0.15)
    expect(all(whole[k] == result[k] for k in ("drives", "cases", "suite", "control", "harder_by", "interval")), f"{whole}")
    expect({p["class"]: (p["drives"], p["says"]) for p in parts} == {
        "day": (300, "within the margin"), "dawn_dusk": (40, "easier"), "night": (40, "harder"), "not known": (11, "too few drives")}, f"{parts}")
    expect({p["control"] for p in parts} == {0.3} and next(p for p in parts if p["class"] == "not known")["interval"][0] > 0, f"{parts}")
    night = next(p for p in parts if p["class"] == "night")
    expect(tuple(night["interval"]) == intervals.between([1.0] * 30 + [0.0] * 10, [1.0] * 90 + [0.0] * 210, intervals.together(4)), f"{night}")
    # a case that the recorded driver fails counts in no class, and in the control it counts for none
    unfit = frozenset({"n0-1:tracks:5000000", "c0-1:tracks:5000000", *(f"x{k}-1:tracks:5000000" for k in range(12))})
    without = {p["class"]: p for p in compare_suites.by_class(suite, on_suite, on_control, "failed", 0.15, unfit)}
    expect(without["night"]["drives"] == 39 and without["day"]["control"] == 89 / 299, f"{without}")
    expect((without["not known"]["interval"], without["not known"]["says"]) == (None, "too few drives"), f"{without['not known']}")
    # with too few drives for an answer about the suites, there is none about a class
    few = compare_suites.by_class(suite, on_suite, on_control[:29], "failed", 0.15)
    expect({p["says"] for p in few} == {"too few drives"} and few[3]["class"] == "night", f"{few}")


def test_the_scenes_of_a_comparison(evaluation):
    """Each is from one of the two suites, and says how the policy did there."""
    import compare_suites

    both = {"suite": _suite({"a-1": {"condition": "night", "traffic": 0.99}, "b-1": {}, "c-1": {}, "d-1": {}}),
            "control": _suite({"p-1": {}, "q-1": {}, "r-1": {}})}
    rows = {"suite": _ends(both["suite"], {"b-1": {2, 3}, "c-1": None, "d-1": True}, seeds=4), "control": _ends(both["control"], {"q-1": True, "r-1": True})}
    found = compare_suites.scenes(both, rows, frozenset({"d-1:tracks:5000000", "r-1:tracks:5000000"}))
    expect([(s["clip_id"], s["fails"], "suite" in s, "control" in s) for s in found] == [
        ("b-1", "suite", True, False), ("q-1", "control", False, True), ("a-1", "neither", True, False), ("p-1", "neither", False, True)], f"{found}")
    expect(found[0]["suite"] == {"failed": 0.5, "score": 0.45, "seed": 2, "outcome": "collision", "partner": "car-7", "after_s": 2.5}, f"{found[0]}")
    expect((found[2]["condition"], found[2]["traffic"], found[2]["perception"], found[2]["drive_id"], found[2]["takeover_us"]) == ("night", 0.99, None, "a", 5_000_000)
           and found[2]["classes"] == {"situation": "not known", "condition": "night", "traffic": "98-100%", "perception": "not known"}, f"{found[2]}")


# ── a comparison from its file to its verdict ────────────────────────────────────────────

TERMS = {"name": "mine", "question": "is it?", "suite": "synthetic-busy", "control": "synthetic-quiet", "policy": "constant_velocity", "margin": 0.15}
HARDER = {("constant_velocity", "synthetic-busy"): 1.0, ("constant_velocity", "synthetic-quiet"): 0.6}


class _Compared(Runs):
    place = "comparisons"


@pytest.fixture
def written(evaluation, tmp_path):
    """The comparison with these terms in a file, checked."""
    import yaml

    import compare_suites

    def write(**changes):
        terms = {k: v for k, v in {**TERMS, **changes}.items() if v is not ...}
        path = tmp_path / f"{terms['name']}.yaml"
        path.write_text(yaml.safe_dump(terms))
        return compare_suites.load(str(path))
    return write


@pytest.fixture
def decide(tmp_path, monkeypatch):
    import compare_suites
    import run_suite

    def decide(terms, *what, version=1, started=None, places=None, **how):
        runs = _Compared(tmp_path, *what, **how)
        runs.version, runs.started = version, started or runs.started
        monkeypatch.setattr(run_suite, "run", lambda suite, policy, **more: {
            **runs(suite, policy, **more), "run_id": f"{suite['name']}--{policy}--{version if policy == terms['policy'] else 0}"})
        decide.said, decide.seeds, decide.given_up = [], runs.seeds, runs.given_up
        done = compare_suites.decide(terms, runs=str(tmp_path), say=decide.said.append, **(places or {}))
        stored = json.loads((tmp_path / "comparisons" / "mine" / "verdict.json").read_text())
        expect(stored == {k: v for k, v in done.items() if k != "folder"}, "what is stored is not what is returned")
        return done, runs.asked
    return decide


def test_a_comparison_goes_from_its_terms_to_a_verdict(written, decide):
    import compare_suites
    import suites

    terms = written(seeds=2)
    done, asked = decide(terms, HARDER, places={"policy": {"policy_python": "a", "policy_at": "b"}, "cache": "c"})
    expect(done["verdict"] == "harder" and (done["result"]["suite"], done["result"]["control"]) == (1.0, 0.6), f"{done['result']}")
    where = {"cache": "c", "runs": ...}
    expect([(who, suite, {**how, "runs": ...}) for who, suite, _, how in asked] == [
        ("replay_human", "synthetic-busy", where), ("replay_human", "synthetic-quiet", where),
        *(("constant_velocity", suite, {**where, "policy_python": "a", "policy_at": "b"}) for suite in ("synthetic-busy", "synthetic-quiet"))], f"{asked}")
    expect(done["runs"] == {f"{role}{who}": f"synthetic-{suite}--{policy}--{k}" for role, policy, k in (("recorded_", "replay_human", 0), ("", "constant_velocity", 1))
                            for who, suite in (("suite", "busy"), ("control", "quiet"))}, f"{done['runs']}")
    expect([done[k] for k in ("suite_sha256", "control_sha256")] == [suites.load(name)["sha256"] for name in ("synthetic-busy", "synthetic-quiet")]
           and done["seeds"] == 2 and decide.seeds == [2] * 4 and done["tried"] == done["runs"]["suite"] and done["releases"] == {"suite": None, "control": None}, f"{done}")
    expect([(x["aspect"], x["class"], x["drives"], x["says"]) for x in done["classes"]] == [
        ("all", "all", 30, "harder"), *(("situation", name, 10, "too few drives") for name in ("braking", "crossing", "standing"))], f"{done['classes']}")
    expect([sum(scene["fails"] == who for scene in done["scenes"]) for who in ("suite", "control", "neither")] == [30, 18, 12], "the scenes")
    expect(not done["remarks"] and not done["earlier"], f"{done['remarks']}")
    expect(decide.said[2:] == ["  suite             synthetic-busy: constant_velocity 100.0% in 30 drives, 30 cases",
                               "  control           synthetic-quiet: constant_velocity 60.0% in 30 drives, 30 cases"], f"{decide.said}")
    alike, _ = decide(terms, {"constant_velocity": 0.0}, version=2)
    expect(alike["verdict"] == "not harder" and compare_suites.EXIT[alike["verdict"]] == 10, f"{alike['why']}")


def test_a_comparison_says_what_makes_it_uncertain(written, decide, monkeypatch):
    """What a reader could not know from the numbers alone."""
    import suites

    terms, load = written(), suites.load

    def told(changes=None, **how):
        with monkeypatch.context() as m:
            m.setattr(suites, "load", lambda name: {**load(name), **(changes or {}).get(name, {})})
            done, _ = decide(terms, HARDER, **how)
        expect(done["verdict"] in ("harder", "inconclusive"), f"{done['why']}")
        return done["remarks"], decide.said

    busy, quiet = (load(name) for name in ("synthetic-busy", "synthetic-quiet"))
    expect(told()[0] == [], "nothing to say")
    # what the input check could not tell, which is about the clips of one of the two
    expect(told(checked=["could not tell: slope"])[0] == [f"{name}: could not tell: slope" for name in ("synthetic-busy", "synthetic-quiet")], "whose clips?")
    # suites of a release, neither of which knows its drives
    said = told({name: {"note": suites.NO_DRIVES, "release": "2027-01", "chosen": chosen} for name, chosen in (
        ("synthetic-busy", "all 30 clips in Gold"), ("synthetic-quiet", "30 drawn from 90 clips outside Gold"))})
    expect(said[0] == [suites.NO_DRIVES], f"{said[0]}")
    expect("suite             synthetic-busy (all 30 clips in Gold, release 2027-01): constant_velocity" in "\n".join(said[1])
           and "control           synthetic-quiet (30 drawn from 90 clips outside Gold, release 2027-01): constant_velocity" in "\n".join(said[1]), f"{said[1]}")
    # one drive with clips in both
    first, other = next(iter(busy["clips"])), next(iter(quiet["clips"]))
    shared = {**quiet["clips"], other: {**quiet["clips"][other], "drive": busy["clips"][first]["drive"]}}
    remark, = told({"synthetic-quiet": {"clips": shared}})[0]
    expect(remark.startswith("1 drives have clips in both suites"), remark)
    # the moment of the heaviest traffic is not known for all of them
    cases = {suite["name"]: [{**case, "peak_us": None if k < none else 9_000_000} for k, case in enumerate(suite["cases"])] for suite, none in ((busy, 0), (quiet, 3))}
    remark, = told({name: {"cases": there} for name, there in cases.items()})[0]
    expect(remark == "the policy takes over before the heaviest traffic in 30 of 30 cases of synthetic-busy and in 27 of 30 cases of synthetic-quiet. For the others "
           "no such moment is known, and it takes over 4 s into the clip", remark)
    expect(told({name: {"cases": [{**case, "peak_us": 9_000_000} for case in there]} for name, there in cases.items()})[0] == [], "it is known for all of them")
    # clips in which nobody has been seen by the start of the drive, or after its end, are in no suite. There may be more of them outside Gold
    lost = [{"clip_id": f"lost-{k}", "reason": "early_peak" if k == 0 else "not_covered", "detail": ""} for k in range(3)]
    remark, = told({"synthetic-quiet": {"left_out": lost}})[0]
    expect(remark == "clips without a case: 0 of 30 for synthetic-busy and 3 of 33 for synthetic-quiet (2 x ego motion or labels do not reach from the decision "
           "to the horizon, 1 x the heaviest traffic comes too early in the clip). Quiet clips can drop out in this way, and a suite that has lost them tends to be "
           "harder than the clips it stands for", remark)
    remark, = told({name: {"left_out": lost[:1]} for name in ("synthetic-busy", "synthetic-quiet")})[0]
    expect(remark == "clips without a case: 1 of 31 for synthetic-busy (1 x the heaviest traffic comes too early in the clip) and 1 of 31 for "
           "synthetic-quiet (1 x the heaviest traffic comes too early in the clip)", remark)
    # somebody has looked before the terms were written down
    remark, = told(started="2020-01-01T00:00:00Z")[0]
    expect(remark == "constant_velocity had already run on synthetic-busy and synthetic-quiet when these terms were registered, so they may have been chosen "
           "with its results in view", remark)
    remark, = told(withdrawn=(("constant_velocity", "synthetic-quiet"),))[0]
    expect(remark == "not compared: 30 of 30 cases of synthetic-quiet, whose clips have been withdrawn from the dataset", remark)
    expect(any("no case that could be judged" in line for line in decide.said) and not any("None" in line for line in decide.said), f"{decide.said}")


def test_a_policy_that_does_not_run_as_it_was_trained_is_named(written, decide, monkeypatch):
    import registry

    real = registry.policy
    monkeypatch.setattr(registry, "policy", lambda name: {**real(name), "adapted": ["the camera is not its own"] if name == "constant_velocity" else []})
    done, _ = decide(written(), HARDER)
    expect(done["remarks"] == ["constant_velocity runs adapted: the camera is not its own"], f"{done['remarks']}")


def test_in_open_loop_it_is_about_plans(written, decide, tmp_path, monkeypatch, adapter):  # noqa: F811
    import scorecard
    import suites

    monkeypatch.setattr(suites, "FOLDER", str(tmp_path / "suites"))
    clips = {"many": [f"{kind}-{k:02}" for kind in ("standing", "crossing", "braking") for k in range(1, 11)], "few": [f"bend-{k:02}" for k in range(1, 13)]}
    for name, of in clips.items():
        suites.save(suites.build(adapter, name, "open_loop", of), str(tmp_path / "suites"))
    done, _ = decide(written(suite="many", control="few"), {})
    expect(done["level"] == "open_loop" and done["remarks"] == [
        "this is about plans that nobody has carried out. A suite that is harder to plan for need not be harder to drive"], f"{done['remarks']}")
    expect(done["verdict"] == "inconclusive" and "12 drives are too few" in done["why"], f"{done['why']}")
    folder = tmp_path / "comparisons" / "mine"
    done.pop("folder")
    for scene in done["scenes"]:
        scene.update({who: {**scene[who], "outcome": None} for who in ("suite", "control") if who in scene})
    (folder / "verdict.json").write_text(json.dumps(done))
    for run_id in done["runs"].values():
        (tmp_path / run_id).mkdir()
        monkeypatch.setattr(scorecard.run_suite, "rows_of", lambda folder: {})
    scorecard.write(str(folder), str(tmp_path))
    shown = _data(folder / "scorecard.html")
    expect({scene["no_drawing"] for scene in shown["scenes"]} == {"Nobody has driven here: in open loop a policy only plans"}, f"{shown['scenes'][0]}")


def test_a_comparison_stops_when_nobody_can_be_judged(written, decide):
    terms = written()
    for suite, before in (("synthetic-busy", 1), ("synthetic-quiet", 2)):
        broken, asked = decide(terms, {("replay_human", suite): 0.10, **HARDER})
        expect(broken["verdict"] == "stopped" and f"the recorded driver fails in 3 of 30 cases of {suite}: something is wrong" in broken["why"]
               and len(asked) == before and broken["result"] is None and broken["tried"] is None, f"{broken['why']}")
    # few such cases are left out of either suite, and of all that is said about them
    unfit, _ = decide(terms, {"replay_human": 0.03, **HARDER})
    expect(unfit["verdict"] == "inconclusive" and "29 drives are too few" in unfit["why"] and (unfit["result"]["left_out"], unfit["result"]["control_left_out"]) == (1, 1)
           and unfit["classes"][0]["cases"] == 29 == sum(part["cases"] for part in unfit["classes"][1:]) and len(unfit["scenes"]) == 58, f"{unfit['result']}")
    expect(all(f"  recorded driver   fails in 1 of 30 cases of {suite}, which are left out" in decide.said for suite in ("synthetic-busy", "synthetic-quiet")), f"{decide.said}")
    unfinished, _ = decide(terms, HARDER, incomplete=("constant_velocity",))
    expect(unfinished["verdict"] == "stopped" and "the run of constant_velocity on synthetic-busy is incomplete" in unfinished["why"]
           and "Start the comparison again" in unfinished["why"], f"{unfinished['why']}")


def test_what_the_simulator_cannot_finish_counts_for_nobody(written, decide):
    """The recorded driver finds out in each of the two suites. Its cases are known before the policy starts."""
    done, _ = decide(written(), HARDER, never={"synthetic-busy": 1})
    expect(done["verdict"] == "inconclusive" and "29 drives are too few" in done["why"] and (done["result"]["cases"], done["result"]["control_cases"]) == (29, 30)
           and len(done["scenes"]) == 59, f"{done['why']}")
    expect([(policy, suite, list(given.values())) for policy, suite, given in decide.given_up] == [
        ("replay_human", "synthetic-busy", []), *((policy, suite, ["ValueError: it turns"]) for policy, suite in (
            ("replay_human", "synthetic-quiet"), ("constant_velocity", "synthetic-busy"), ("constant_velocity", "synthetic-quiet")))], f"{decide.given_up}")
    expect(decide.said[:2] == ["  recorded driver   fails in 0 of 30 cases of synthetic-busy, and the simulator cannot finish 1, which are left out",
                               "  recorded driver   fails in 0 of 30 cases of synthetic-quiet"], f"{decide.said}")
    expect(done["remarks"] == ["synthetic-busy: the simulator cannot finish 1 of 30 cases, not even with the recorded driver, and nobody is judged by them. It says "
                               "of the first one: ValueError: it turns"], f"{done['remarks']}")


def test_terms_cannot_be_changed_afterwards(written, decide, tmp_path):
    import compare_suites

    first, _ = decide(written(), HARDER)
    registered = (tmp_path / "comparisons" / "mine" / "registered.json").read_text()
    again, _ = decide(written(question="worded better"), HARDER)
    expect(again["sha256"] == first["sha256"] and again["registered_at"] == first["registered_at"], "the same terms are another comparison")
    for change in ({"margin": 0.05}, {"measure": "score"}, {"seeds": 3}, {"policy": "stationary"}, {"suite": "synthetic-closed"}, {"control": "synthetic-closed"}):
        with pytest.raises(compare_suites.registered.TermsError, match="the comparison 'mine' was registered on .* with other terms"):
            decide(written(**change), {})
    expect((tmp_path / "comparisons" / "mine" / "registered.json").read_text() == registered, "it has been overwritten")
    terms = json.loads(registered)["comparison"]
    expect(terms["critical"] == 2.15 and {k: terms[k] for k in TERMS} == TERMS and terms["measure"] == "failed", f"{terms}")


def test_every_further_version_is_counted(written, decide):
    terms = written()
    first, _ = decide(terms, {"constant_velocity": 0.0})
    same, _ = decide(terms, {"constant_velocity": 0.0})
    expect(first["verdict"] == same["verdict"] == "not harder" and not same["earlier"] and not same["remarks"], f"{same['earlier']}")
    decide(terms, {}, version=2, incomplete=("constant_velocity",))         # nobody was judged
    third, _ = decide(terms, HARDER, version=3)
    expect(third["verdict"] == "harder" and [x["verdict"] for x in third["earlier"]] == ["not harder"], f"{third['earlier']}")
    expect(any("made with 1 other version(s) of constant_velocity before" in r for r in third["remarks"]), f"{third['remarks']}")


def test_a_comparison_that_could_not_decide_anything_is_refused(written, adapter, tmp_path, monkeypatch):  # noqa: F811
    import compare_suites
    import run_suite
    import suites

    wrong = compare_suites.registered.TermsError
    for change, why in (({"control": "synthetic-busy"}, "synthetic-busy is compared with itself"),
                        ({"control": "synthetic-open"}, "alike in everything but their clips, and level is closed_loop_tracks in synthetic-busy and open_loop in synthetic-open"),
                        ({"control": "random-clips"}, "there is no suite 'random-clips'.*mine.yaml may say how it is built"),
                        ({"margin": 0.3}, "at most 0.2"), ({"margin": 0}, "above 0"), ({"margin": ...}, "'margin' is missing"), ({"seeds": 0}, "0 seeds"),
                        ({"measure": "auto"}, "'auto' is not"), ({"baseline": "route_idm"}, "no field is called"), ({"policy": ...}, "'policy' is missing")):
        with pytest.raises(wrong, match=why):
            written(**change)
    with pytest.raises(run_suite.RunError, match="image_follower cannot run on synthetic-busy"):
        written(policy="image_follower")
    with pytest.raises(wrong, match="there is no comparison 'nobody'"):
        compare_suites.load("nobody")
    # another suite of the same name, from a file
    other = {**suites.load("synthetic-quiet"), "name": "synthetic-busy"}
    file = suites.save({**other, "sha256": suites._hash(other)}, str(tmp_path))
    with pytest.raises(wrong, match="both suites are called synthetic-busy, and nobody could tell them apart"):
        written(control=file)
    # other rules than the first suite: nobody could say where a difference comes from
    monkeypatch.setattr(suites, "FOLDER", str(tmp_path / "suites"))
    lead, bend = ([f"{kind}-{k:02}" for k in range(1, 4)] for kind in ("lead", "bend"))
    suites.save(suites.build(adapter, "one", "closed_loop_tracks", lead), str(tmp_path / "suites"))
    for name, rule, why in (("short", {"drive_s": 8.0}, "drive_s is 12.0 in one and 8.0 in other"), ("late", {"takeover_s": 6.0}, "takeover_s is 4.0 in one and 6.0"),
                            ("more", {"history_s": 3.0}, "history_s is .* in one and 3.0")):
        suites.save(suites.build(adapter, "other", "closed_loop_tracks", bend, **rule), str(tmp_path / "suites" / name))
        (tmp_path / "suites" / "other.json").write_text((tmp_path / "suites" / name / "other.json").read_text())
        with pytest.raises(wrong, match=why):
            written(suite="one", control="other")


def test_the_exit_code_tells_the_answers_apart_from_a_crash(written, tmp_path, monkeypatch, capsys):
    import compare_suites
    import run_suite

    written()

    def ends(fails, *more, **how):
        monkeypatch.setattr(run_suite, "run", _Compared(tmp_path, fails, **how))
        with pytest.raises(SystemExit) as end:
            compare_suites.main([str(tmp_path / "mine.yaml"), "--runs", str(tmp_path), *more])
        return end.value.code

    expect(ends(HARDER) == 0, "harder")
    said = capsys.readouterr()
    expect("mine: is synthetic-busy harder than synthetic-quiet for constant_velocity?" in said.out and
           "HARDER: synthetic-busy against synthetic-quiet for constant_velocity: it is harder, by at least 16.6 points" in said.out, said.out)
    expect(re.search(r"  difference        \+40\.0 points \(above zero is harder\), 95% interval \+16\.6 to \+59\.3, margin \+15\.0\n", said.out) and
           re.search(r"  by situation\n    braking +10 +100\.0% +\+40\.0 \(-7\.1 to \+63\.5\) +too few drives\n", said.out), said.out)
    codes = [ends({}), ends({("constant_velocity", "synthetic-busy"): 0.2}), ends({}, incomplete=("replay_human",))]
    said = capsys.readouterr().out
    expect(codes == [10, 11, 12] and all(f"\n{word}: synthetic-busy against" in said for word in ("NOT HARDER", "INCONCLUSIVE", "STOPPED")), f"{codes} {said}")
    expect(ends({}, "--expect", "not harder") == 0 and ends(HARDER, "--expect", "not harder") == 1, "--expect")

    def crash(*a, **k):
        raise RuntimeError("AlpaSim has stopped")
    monkeypatch.setattr(run_suite, "run", crash)
    for more in ([], ["--expect", "stopped"]):
        with pytest.raises(SystemExit) as end:
            compare_suites.main([str(tmp_path / "mine.yaml"), "--runs", str(tmp_path), *more])
        expect(end.value.code == 2 and "AlpaSim has stopped" in capsys.readouterr().err, "a crash looks like an answer")


def test_the_comparisons_in_the_repository(adapter, tmp_path, monkeypatch):  # noqa: F811
    """The suites of NVIDIA's dataset are not in the repository. Built as the first of the two files says, both can be compared."""
    import compare_suites
    import suites

    expect(compare_suites.names() == ["nvidia-constant-velocity", "nvidia-route-idm", "synthetic-constant-velocity", "synthetic-route-idm"], "add it here")
    for name in ("synthetic-constant-velocity", "synthetic-route-idm"):
        terms = compare_suites.load(name)
        expect((terms["suite"], terms["control"]) == ("synthetic-busy", "synthetic-quiet"), f"{terms}")
    monkeypatch.setattr(suites, "FOLDER", str(tmp_path / "suites"))             # the project's own may have them by now
    monkeypatch.setattr(suites, "MANIFESTS", str(tmp_path / "manifests"))
    for name in ("nvidia-constant-velocity", "nvidia-route-idm"):
        with pytest.raises(compare_suites.registered.TermsError, match=f"there is no suite 'gold-tracks'.*{name}.yaml may say how it is built"):
            compare_suites.load(name)

    said = open(os.path.join(compare_suites.COMPARISONS, "nvidia-constant-velocity.yaml"), encoding="utf-8").read()
    commands = re.findall(r"^#   python suites\.py (build .*)$", said, re.M)
    where, = re.findall(r"^#   R=(.*)$", said, re.M)
    expect(len(commands) == 2 and where.startswith("../user_data/releases/nvidia/"), f"{commands} {where}")
    path = tmp_path / "2027-01.json"
    path.write_text(json.dumps(_release({f"crossing-{k:02}": 11_000_000 for k in range(1, 4)}, {f"bend-{k:02}": None for k in range(1, 13)})))
    for command in commands:
        suites.main([*command.replace("$R", str(path)).replace("3174", "3").split(), "--folder", suites.FOLDER])
    for name in ("nvidia-constant-velocity", "nvidia-route-idm"):
        terms = compare_suites.load(name)
        both = [suites.load(terms[who]) for who in ("suite", "control")]
        expect([suite["chosen"] for suite in both] == ["all 3 clips in Gold", "3 drawn from 12 clips outside Gold"], f"{both}")


# ── the page ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def compared(pretend, tmp_path):  # noqa: F811
    """A comparison that has gone from nothing to its page, with drives of a simulator that nobody needs to install: constant_velocity
    keeps its speed and heading, route_idm drives the recorded way."""
    import yaml

    import compare_suites

    def compare(expects=0, **other):
        (tmp_path / "mine.yaml").write_text(yaml.safe_dump({**TERMS, **other}))
        pretend()
        with pytest.raises(SystemExit) as end:
            compare_suites.main([str(tmp_path / "mine.yaml"), "--runs", str(tmp_path / "runs")])
        expect(end.value.code == expects, f"it ends with {end.value.code}")
        return tmp_path / "runs" / "comparisons" / "mine"
    return compare


def test_a_comparison_comes_with_its_page(compared, capsys, tmp_path):
    import provenance
    import scorecard

    folder, runs = compared(), str(tmp_path / "runs")
    page, said = folder / "scorecard.html", capsys.readouterr().out.splitlines()
    expect(said[-1] == str(page), "nobody gets to know where it is")
    readme = (LAKEHOUSE / "evaluation/README.md").read_text(encoding="utf-8")
    example = re.search(r"```text\nsynthetic-constant-velocity: (.*?)\n```", readme, re.S).group(1)
    said = "\n".join(line for line in said if not line.startswith(("[", str(tmp_path))))
    expect(said == f"mine: {example}", f"the README shows something else than\n{said}")
    shown, verdict = _data(page), json.loads((folder / "verdict.json").read_text())
    expect("<title>mine: synthetic-busy against synthetic-quiet for constant_velocity</title>" in page.read_text(encoding="utf-8"), "another title")
    expect(shown["classes"] == verdict["classes"] and shown["result"] == verdict["result"] and "gate" not in shown, "another verdict")
    expect([run["role"] for run in shown["runs"]] == ["recorded_suite", "recorded_control", "suite", "control"] and
           all(run["code_sha"] == provenance.commit() and run["finished_at"] and run["policy_title"] for run in shown["runs"]), f"{shown['runs']}")
    expect((shown["suite"]["name"], shown["control"]["name"], shown["policy"]["name"]) == ("synthetic-busy", "synthetic-quiet", "constant_velocity"), f"{shown['suite']}")
    expect([s["episode_id"] for s in shown["scenes"]] == [s["episode_id"] for s in verdict["scenes"]] and len(shown["scenes"]) == 60, "other scenes")
    hit = 0
    for scene in shown["scenes"]:
        who, = {"suite", "control"} & set(scene)
        end, g = scene[who], scene["drawing"]
        expect(end["drive"].startswith(verdict["runs"][who]) and os.path.exists(os.path.join(runs, end["drive"])), f"{end}")
        expect(g[who][0] == [0.0, 0.0, -90.0] and {"suite", "control"} & set(g) == {who} and len(g[who]) == len(g["times"]), f"{set(g)}")
        if end["partner"]:
            hit += 1
            expect(apart_at_the_end({**g, "candidate": g[who]}, end) <= 0.05, f"{scene['clip_id']}: {end['partner']} is not where it is hit")
    expect(hit > 25, f"{hit} of 60 hit somebody")

    # the two suites take turns, those first in which somebody fails
    scorecard.write(str(folder), runs, drawings=6)
    drawn = [("suite" in s, s["fails"]) for s in _data(page)["scenes"] if "drawing" in s]
    expect(drawn == [(True, "suite")] * 3 + [(False, "control")] * 3, f"{drawn}")
    page.unlink()
    scorecard.main(["comparisons/mine", "--runs", runs, "--drawings", "0"])
    expect(sum("drawing" in s for s in _data(page)["scenes"]) == 0, "no page")
    for name, why in (("comparisons/nobody", "run compare_suites.py nobody first"), ("suites/mine", "'suites/mine' is neither the name of a gate nor")):
        with pytest.raises(SystemExit, match=why):
            scorecard.main([name, "--runs", runs])


READ = """
        const text = what => $(what).map(node => node.textContent), rows = () => $(".list tbody tr").map(row => [...row.cells].slice(0, 2).map(cell => cell.textContent));
        const across = (node, name) => parseFloat(node.getAttribute(name)), marks = $(".classes tbody tr:not(.group)").map(row => {
            const line = [...row.querySelectorAll("svg line")].pop(), circle = row.querySelector("svg circle");
            return [across(line, "x1"), across(circle, "cx"), across(line, "x2"), circle.getAttribute("fill")];
        });
        const view = () => ({clip: text(".view h2")[0], clock: text(".view .player span")[0], follows: $(".view .player").length - 1, hit: $(".view circle").length,
            boxes: Object.fromEntries($(".view svg rect").map(box => [box.getAttribute("fill"), box.getAttribute("transform")])),
            legend: $(".view .legend > span").map(key => [key.textContent, key.firstChild.style.background])});
"""


@needs_a_browser
def test_a_reader_gets_from_a_comparison_to_a_scene(compared, tmp_path):
    import suites

    # the suites from files this time: the page has their names all the same
    page = compared(**{who: suites.save(suites.load(TERMS[who]), str(tmp_path)) for who in ("suite", "control")}) / "scorecard.html"
    seen = _in_a_browser(page, READ + """
        const seen = {verdict: text(".verdict")[0].trim(), title: text("h1")[0], big: text(".facts .big"), small: text(".facts .small"), marks, all: rows(),
                      classes: $(".classes tbody tr:not(.group)").map(row => [...row.cells].filter(cell => !cell.classList.contains("plot")).map(cell => cell.textContent)),
                      head: text(".list th"), groups: text(".filters button"), first: view()};
        $(".classes button.link").find(button => button.textContent === "crossing").click();
        seen.crossing = rows();
        $(".filters button")[0].click();
        $(".filters button")[2].click();
        seen.control = rows();
        $(".list button.link")[0].click();
        seen.chosen = view();
        $(".classes tbody tr")[2].dispatchEvent(new PointerEvent("pointermove", {clientX: 9, clientY: 9}));
        seen.tip = $(".tip")[0].innerText;
        return seen;
    """, tmp_path)
    shown = _data(page)
    expect((seen["verdict"], seen["title"]) == ("▲ harder", "synthetic-busy against synthetic-quiet for constant_velocity"), f"{seen['verdict']} {seen['title']}")
    expect(seen["big"][:2] == ["100.0%", "60.0%"] and seen["big"][2:] == ["+40.0", "30 and 30"] and "30 and 30 cases" in seen["small"], f"{seen['big']} {seen['small']}")
    expect(seen["classes"] == [["all", "30", "100.0%", "+40.0 (+16.6 to +59.3)", "▲ harder"], *(
        [name, "10", "100.0%", "+40.0 (−7.1 to +63.5)", "? too few drives"] for name in ("braking", "crossing", "standing"))], f"{seen['classes']}")
    for part, (low, middle, high, color) in zip(shown["classes"], seen["marks"], strict=True):
        there = [50 + 50 * share / 0.75 for share in (part["interval"][0], part["harder_by"], part["interval"][1])]     # the axis ends at 75 points
        expect(np.allclose((low, middle, high), there, atol=1e-6) and color == ("var(--suite)" if part["says"] == "harder" else "var(--neutral)"), f"{part} {low} {middle} {high}")
    expect(seen["head"] == ["clip", "suite", "situation", "constant_velocity"] and len(seen["all"]) == 60, f"{seen['head']}")
    expect(seen["groups"] == ["all (60)", "fails in synthetic-busy (30)", "fails in synthetic-quiet (18)", "does not fail (12)"], f"{seen['groups']}")
    expect(sorted(seen["crossing"]) == [[f"crossing-{k:02}", "synthetic-busy" if k < 11 else "synthetic-quiet"] for k in range(1, 13)], f"{seen['crossing']}")
    # the class is still chosen: of the control, two clips are in it, and the policy fails in both
    expect(seen["control"] == [["crossing-11", "synthetic-quiet"], ["crossing-12", "synthetic-quiet"]], f"{seen['control']}")
    expect(seen["tip"].startswith("+40.0 (") and "situation: braking, 10 drives" in seen["tip"] and "100.0%, and 60.0% in synthetic-quiet" in seen["tip"], seen["tip"])
    for who, there in (("suite", seen["first"]), ("control", seen["chosen"])):
        scene = next(s for s in shown["scenes"] if s["clip_id"] == there["clip"])
        g, k, other = scene["drawing"], scene["drawing"]["times"].index(float(there["clock"].split()[0])), {"suite": "control", "control": "suite"}[who]
        expect(who in scene and there["follows"] == 0 and there["clock"] == f"{scene[who]['after_s']:.1f} s" and there["hit"] == 1, f"{there}")
        found = [float(n) for n in re.findall(r"-?[\d.]+", there["boxes"][f"var(--{who})"])]
        expect(np.allclose(found, g[who][k]) and f"var(--{other})" not in there["boxes"], f"{who} at {found}, not at {g[who][k]}")
        expect(["constant_velocity", f"var(--{who})"] in there["legend"], f"{there['legend']}")


@needs_a_browser
def test_a_page_of_a_comparison_in_every_state(compared, tmp_path):
    """From a policy that copes with both suites to a comparison that could not be made, and with thousands of scenes."""
    import scorecard

    folder = compared(expects=10, policy="route_idm", measure="score", margin=0.2)
    alike = json.loads((folder / "verdict.json").read_text())
    before = {"verdict": "inconclusive", "finished_at": "2026-12-01T10:11:12Z", "result": {**alike["result"], "suite": 0.4}}
    result, one = alike["result"], alike["scenes"][0]
    easier = {**result, "harder_by": -0.3, "interval": [-0.4, -0.2]}
    nobody = {k: None for k in ("suite", "control", "harder_by", "interval")}
    many = [{**one, "episode_id": f"{k}", "clip_id": f"clip-{k}"} for k in range(1203)]
    for change, sign, says in (
            ({"earlier": [before], "remarks": ["<b>mind</b>"], "result": {**result, "control_drives": 29, "control_cases": 28}},
             "≈ not harder", ["This comparison was made with 1 other version(s) of route_idm before: inconclusive on 2026-12-01 10:11 UTC (0.400)",
                              "<b>mind</b>", "30 and 29", "30 and 28 cases", "up to 20.0 points harder", "← easier"]),
            ({"result": easier, "why": "it is easier, by at least 20.0 points", "classes": [{**part, "says": "easier", "harder_by": -0.3, "interval": [-0.4, -0.2]} for part in alike["classes"]]},
             "▼ not harder", ["▼ easier", "−30.0 (−40.0 to −20.0)"]),
            ({"result": None, "classes": [], "scenes": [], "verdict": "stopped", "why": "nobody knows"}, "■ stopped", ["nobody knows"]),
            ({"result": {**result, **nobody}, "classes": [{**part, **nobody, "drives": 0, "cases": 0, "says": "too few drives"} for part in alike["classes"]],
              "scenes": [], "verdict": "inconclusive", "why": "nothing there"}, "? inconclusive", ["nothing there"]),
            ({"scenes": many}, "≈ not harder", ["show more: 703 are not listed yet"])):
        (folder / "verdict.json").write_text(json.dumps({**alike, **change}))
        scorecard.write(str(folder), str(tmp_path / "runs"), drawings=2)
        seen = _in_a_browser(folder / "scorecard.html", READ + """
            const said = document.body.innerText, listed = [rows().length];
            for (let more; (more = $(".list button.link").find(button => button.textContent.startsWith("show more"))) && listed.length < 9;) { more.click(); listed.push(rows().length); }
            return [text(".verdict")[0].trim(), said, listed];
        """, tmp_path)
        expect(seen[0] == sign and all(words in seen[1] for words in says), f"{seen[0]}, not {sign}: {seen[1][:2500]}")
        expect(not any(word in seen[1] for word in ("undefined", "NaN", "null")), seen[1][:2500])
        expect(seen[2] == ([501, 1001, 1203] if len(change.get("scenes", ())) > 500 else [60 if change.get("scenes", True) else 0]), f"{seen[2]}")
