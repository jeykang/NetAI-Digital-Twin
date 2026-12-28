"""The verdict: how often it is wrong, and that nothing about it can be chosen afterwards."""
import json
import math
import os

import pytest

from .contracts import expect

np = pytest.importorskip("numpy")
pytest.importorskip("grpc")
pytest.importorskip("yaml")


# ── how often is it wrong ────────────────────────────────────────────────────────────────

def _chances(n, p, q):
    """Probability of i drives with the first value and j with the last one, for those that matter."""
    logs = [math.lgamma(k + 1) for k in range(n + 1)]
    def term(k, share):
        return k * math.log(share) if k else 0.0
    for i in range(n + 1 if p > 0 else 1):
        for j in range(n - i + 1 if q > 0 else 1):
            rest = 1 - p - q
            if n - i - j and rest <= 0:
                continue
            chance = math.exp(logs[n] - logs[i] - logs[j] - logs[n - i - j] + term(i, p) + term(j, q) + term(n - i - j, rest))
            if chance > 1e-6:
                yield i, j, chance


def _rate(happens, n, values, p, q):
    first, middle, last = values
    return sum(chance for i, j, chance in _chances(n, p, q)
               if happens(np.repeat([first, middle, last], [i, n - i - j, j])))


@pytest.mark.parametrize("margin,n", [(0.10, 42), (0.10, 60), (0.10, 150), (0.05, 88), (0.05, 150), (0.20, 40)])
def test_a_policy_that_is_worse_by_the_margin_hardly_ever_passes(evaluation, margin, n):
    """Exactly, not by drawing numbers: failing more often in `margin` of the drives, whatever share it wins back."""
    import intervals

    expect(n >= intervals.fewest_drives(margin), "no pass is given for so few drives")
    passes = {c: _rate(lambda d: intervals.distance(d, margin) <= -intervals.CRITICAL, n, (1.0, 0.0, -1.0), margin + c, c)
              for c in (0.0, 0.01, 0.03, 0.10, 0.25)}
    expect(max(passes.values()) <= 0.025, f"passes: {passes}")
    expect(max(passes.values()) >= 0.010, f"far stricter than it says: {passes}")


@pytest.mark.parametrize("values,margin,n", [
    ((1.0, -0.02, -0.02), 0.05, 100), ((1.0, -0.1, -0.1), 0.10, 48), ((1.0, -0.3, -0.3), 0.10, 56),     # gains everywhere, crashes in a few
    ((0.12, 0.12, -1.0), 0.10, 180), ((0.102, 0.102, -0.987), 0.05, 94),                                # and the other way round
    ((0.5, 0.0, -1.0), 0.10, 56), ((1.0, 0.76, -1.0), 0.10, 46)])                                       # the worst that a search found
def test_nor_does_it_with_scores_of_any_shape(evaluation, values, margin, n):
    """The usual interval lets the first three pass in up to 5% of the cases."""
    import intervals

    first, middle, last = values
    if middle in (first, last):
        shares = [((margin - last) / (first - last), None)]
        shares = [(p, 1 - p) for p, _ in shares]
    else:
        shares = [((margin - middle - q * (last - middle)) / (first - middle), q) for q in (0.0, 0.02, 0.1, 0.2, 0.3, 0.38)]
    rates = {q: _rate(lambda d: intervals.distance(d, margin) <= -intervals.CRITICAL, n, values, p, q)
             for p, q in shares if p >= 0 and p + q <= 1 + 1e-12}
    expect(rates and max(rates.values()) <= 0.025, f"{rates}")


def test_an_equal_policy_is_hardly_ever_called_worse(evaluation):
    import intervals

    for n in (21, 60, 150):
        for share in (0.05, 0.15, 0.5):
            rate = _rate(lambda d: intervals.distance(d, 0.0) >= intervals.CRITICAL, n, (1.0, 0.0, -1.0), share, share)
            expect(rate <= 0.03, f"{n} drives, differing in {2 * share:.0%}: {rate}")


def test_drives_with_many_scenes_and_seeds(evaluation):
    """Scenes of one drive resemble each other. 2,000 made-up comparisons of a policy that fails 10 points more often."""
    import intervals

    rng, passed = np.random.default_rng(3), 0
    for _ in range(2000):
        hard = rng.beta(0.5, 0.5, 60)                           # of a drive, for both policies
        scenes = rng.integers(1, 6, 60)
        base = np.array([rng.binomial(3, 0.8 * h, k).mean() / 3 for h, k in zip(hard, scenes)])
        new = np.array([rng.binomial(3, 0.8 * h + 0.10, k).mean() / 3 for h, k in zip(hard, scenes)])
        passed += intervals.distance(new - base, 0.10) <= -intervals.CRITICAL
    expect(passed / 2000 <= 0.025, f"{passed / 2000}")


def _tango(b, c, n, margin):
    """Tango's test for paired shares as it is in the books: b fail with the new policy only, c with the old one only."""
    A, B = 2 * n, -b - c + (2 * n - b + c) * margin
    q = (math.sqrt(B * B + 4 * A * c * margin * (1 - margin)) - B) / (2 * A)
    return (b - c - n * margin) / math.sqrt(n * (2 * q + margin * (1 - margin)))


def test_the_distance_is_tangos(evaluation):
    import intervals

    rng, compared = np.random.default_rng(5), 0
    for _ in range(300):
        n = int(rng.integers(20, 300))
        b, c, same = rng.multinomial(n, rng.dirichlet([1, 1, 4]))
        margin = float(rng.uniform(0.02, 0.2))
        d = np.repeat([1.0, -1.0, 0.0], [b, c, same])
        if d.mean() >= margin:
            continue
        theirs, plain = _tango(b, c, n, margin), (d.mean() - margin) / math.sqrt(max(d.var(), 1e-12) / n)
        compared += 1
        # Ours takes the larger of two standard errors, so it lies nearer to zero than either.
        expect(abs(intervals.distance(d, margin) - max(theirs, plain)) < 1e-9, f"{b} {c} {n} {margin}: {intervals.distance(d, margin)} {theirs} {plain}")
    expect(compared > 100, f"{compared}")


def test_the_interval_is_what_the_distance_says(evaluation):
    import intervals

    rng = np.random.default_rng(7)
    for _ in range(60):
        n = int(rng.integers(5, 200))
        d = np.clip(rng.normal(rng.uniform(-0.3, 0.3), 0.3, n), -1, 1) * (rng.random(n) < rng.uniform(0.1, 1))
        low, high = intervals.interval(d)
        expect(-1 <= low <= d.mean() <= high <= 1, f"{low} {d.mean()} {high}")
        for end, sign in ((low, 1), (high, -1)):
            if abs(end) < 1:
                expect(abs(intervals.distance(d, end) - sign * intervals.CRITICAL) < 1e-6, f"{intervals.distance(d, end)}")
        out = [intervals.distance(d, m) for m in np.linspace(high, 1, 20)[1:-1]]
        expect(all(x <= -intervals.CRITICAL + 1e-9 for x in out) and out == sorted(out, reverse=True), "beyond its end the interval goes on")
        mirrored = intervals.interval(-d)
        expect(abs(mirrored[0] + high) < 1e-9 and abs(mirrored[1] + low) < 1e-9, "better and worse are not treated alike")
    # Where all drives end alike, it is Wilson's interval for something that has not been seen.
    unseen = intervals.CRITICAL ** 2 / (60 + intervals.CRITICAL ** 2)
    for d, ends in ((np.zeros(60), (-unseen, unseen)), (np.ones(60), (1 - 2 * unseen, 1)), (-np.ones(60), (-1, 2 * unseen - 1))):
        expect(np.allclose(intervals.interval(d), ends, atol=1e-9), f"{intervals.interval(d)} {ends}")


# ── from rows to a verdict ───────────────────────────────────────────────────────────────

def _rows(failed, *, drive=lambda k: f"d{k}", seeds=1, score=lambda f, k: 0.0 if f else 0.9):
    """One row per case and seed. `failed` holds a value per case: False, True or None (withdrawn)."""
    return [{"episode_id": f"e{k}", "drive_id": drive(k), "situation": "any", "seed": seed, "failed": f,
             "score": None if f is None else score(f, k), "reason": "withdrawn" if f is None else None}
            for k, f in enumerate(failed) for seed in range(1, seeds + 1)]


def test_the_three_verdicts(evaluation):
    import gate

    n = 100
    def verdict(new, old, margin=0.10, measure="failed"):
        return gate.compare(_rows(new), _rows(old), measure, margin)

    half = [k % 2 == 0 for k in range(n)]
    same = verdict(half, half)
    expect(same["verdict"] == "pass" and same["worse_by"] == 0 and same["interval"][1] < 0.05, f"{same}")
    better = verdict([False] * n, half)
    expect(better["verdict"] == "pass" and "better, by at least" in better["why"] and better["interval"][1] < 0, f"{better}")
    expect((better["candidate"], better["baseline"], better["worse_by"]) == (0.0, 0.5, -0.5), f"{better}")
    worse = verdict([True] * n, half)
    expect(worse["verdict"] == "fail" and worse["interval"][0] > 0 and "worse, by at least" in worse["why"], f"{worse}")
    unclear = verdict([f if k % 5 else not f for k, f in enumerate(half)], half)
    expect(unclear["verdict"] == "inconclusive" and unclear["interval"][0] < 0 < 0.10 < unclear["interval"][1] and "about" in unclear["why"], f"{unclear}")
    # Slightly but certainly worse is worse, even within the margin.
    many = verdict([k % 25 == 0 for k in range(1000)], [False] * 1000)
    expect(many["verdict"] == "fail" and 0 < many["interval"][0] < many["interval"][1] < 0.10, f"{many}")
    few = gate.compare(_rows([False] * 30), _rows([True] * 30), "failed", 0.10)
    expect(few["verdict"] == "inconclusive" and "30 drives are too few" in few["why"] and "takes 42" in few["why"], f"{few}")
    expect(gate.compare([], _rows(half), "failed", 0.10)["verdict"] == "inconclusive", "no case, but a verdict")


def test_a_lower_score_is_worse(evaluation):
    import gate

    high, low = (_rows([False] * 100, score=lambda f, k, s=s: s + 0.02 * (k % 2)) for s in (0.90, 0.80))
    expect(gate.compare(high, low, "score", 0.05)["verdict"] == "pass", "the better one does not pass")
    lost = gate.compare(low, high, "score", 0.05)
    expect(lost["verdict"] == "fail" and abs(lost["worse_by"] - 0.10) < 1e-9 and lost["candidate"] < lost["baseline"], f"{lost}")
    expect(gate.compare(low, high, "failed", 0.10)["verdict"] == "pass", "the measure makes no difference")


def test_drives_count_and_not_clips_or_seeds(evaluation):
    """Five clips of each drive with the same end say no more than one of them."""
    import gate

    old = [k % 2 == 0 for k in range(60)]
    new = [f if k % 4 else not f for k, f in enumerate(old)]
    once = gate.compare(_rows(new), _rows(old), "failed", 0.10)
    five = gate.compare(_rows([f for f in new for _ in range(5)], drive=lambda k: f"d{k // 5}"),
                        _rows([f for f in old for _ in range(5)], drive=lambda k: f"d{k // 5}"), "failed", 0.10)
    seeds = gate.compare(_rows(new, seeds=4), _rows(old), "failed", 0.10)
    for other in (five, seeds):
        expect(other["drives"] == 60 and other["interval"] == once["interval"] and other["worse_by"] == once["worse_by"], f"{once} {other}")
    expect(five["cases"] == 300, f"{five}")
    # A drive with many clips weighs as much as one with a single clip.
    uneven = gate.compare(_rows([True] * 9 + [False], drive=lambda k: "long" if k < 9 else "short"),
                          _rows([False] * 10, drive=lambda k: "long" if k < 9 else "short"), "failed", 0.10)
    expect(uneven["drives"] == 2 and uneven["worse_by"] == 0.5, f"{uneven}")
    mixed = _rows([False] * 50, seeds=2)
    for row in mixed:
        row["failed"] = row["seed"] == 2
    expect(gate.compare(mixed, _rows([False] * 50), "failed", 0.10)["worse_by"] == 0.5, "one of two seeds is half a failure")


def test_cases_that_are_not_there_for_both_count_for_neither(evaluation):
    import gate

    new, old = [False] * 60, [False] * 60
    new[3] = None                                               # withdrawn after the baseline had run
    out = gate.compare(_rows(new), _rows(old), "failed", 0.10, frozenset({"e5", "e6"}))
    expect((out["cases"], out["not_in_both"], out["left_out"]) == (57, 1, 2), f"{out}")
    old[5] = True                                               # the recorded driver fails there, too
    expect(gate.compare(_rows(new), _rows(old), "failed", 0.10, frozenset({"e5"}))["baseline"] == 0.0, "it still counts")


# ── a gate from its file to its verdict ──────────────────────────────────────────────────

TERMS = {"name": "mine", "question": "is it?", "suite": "synthetic-closed", "baseline": "constant_velocity",
         "candidate": "route_idm", "measure": "auto", "margin": {"failed": 0.10, "score": 0.05}, "screen": "synthetic-open"}


@pytest.fixture
def written(evaluation, tmp_path):
    """The gate with these terms in a file, checked."""
    import yaml

    import gate

    def write(**changes):
        terms = {k: v for k, v in {**TERMS, **changes}.items() if v is not ...}
        path = tmp_path / f"{terms['name']}.yaml"
        path.write_text(yaml.safe_dump(terms))
        return gate.load(str(path))
    return write


class Runs:
    """In the place of run_suite.run. `fails` says in which part of the cases a policy fails, `scores` what it scores else. Both, and
    `withdrawn`, may name a policy, or a policy on one suite. `checked` is what the input check has to say about the dataset. `never` says
    how many cases of a suite the simulator cannot finish with the recorded driver."""
    place, started = "gates", "2999-01-01T00:00:00Z"

    def __init__(self, folder, fails, scores=(), incomplete=(), converted=(), withdrawn=(), checked=(), never=()):
        self.folder, self.fails, self.scores, self.incomplete, self.asked, self.seeds = folder, dict(fails), dict(scores), incomplete, [], []
        self.version, self.converted, self.withdrawn, self.checked = 1, dict(converted), withdrawn, list(checked)
        self.never, self.given_up = dict(never), []

    def __call__(self, suite, policy, *, seeds=1, runs=None, registration=None, undrivable=None, **how):
        import registry

        registered = self.folder / self.place / "mine" / "registered.json"
        self.asked.append((policy, suite["name"], registration, how))
        self.seeds.append(seeds)
        expect(registered.exists(), f"{policy} runs before the terms have been registered")
        share = self.fails.get((policy, suite["name"]), self.fails.get(policy, 0.0))
        rows = [{"episode_id": c["episode_id"], "clip_id": c["clip_id"], "drive_id": suite["clips"][c["clip_id"]]["drive"], "seed": 1,
                 "reason": None, "failed": failed, "takeover_us": c.get("takeover_us"), "outcome": "collision" if failed else "clean",
                 "end_us": c.get("takeover_us", 0) + (3_500_000 if failed else 12_000_000), "collision_track": "lead" if failed else None,
                 "score": 0.0 if failed else self.scores.get((policy, suite["name"]), self.scores.get(policy, 0.9))}
                for k, c in enumerate(suite["cases"]) for failed in [k < share * len(suite["cases"])]]
        gone = policy in self.withdrawn or (policy, suite["name"]) in self.withdrawn
        if gone:                                                # all clips of the suite, before this policy ran
            rows = [{**row, **dict.fromkeys(("failed", "score", "outcome", "end_us", "collision_track")), "reason": "withdrawn"} for row in rows]
        self.given_up.append((policy, suite["name"], dict(undrivable)))
        never = {row["episode_id"]: "ValueError: it turns" for row in rows[len(rows) - self.never.get(suite["name"], 0):]} if policy == "replay_human" else undrivable
        rows = [{**row, **dict.fromkeys(("failed", "score", "outcome", "end_us", "collision_track")), "reason": "undrivable", "detail": never[row["episode_id"]]}
                if row["episode_id"] in never else row for row in rows]
        return {"run_id": f"{suite['name']}--{policy}--{self.version if registration else 0}", "complete": policy not in self.incomplete,
                "missing": {"simulation_failed": 2}, "rows": rows, "policy": policy, "adapted": registry.policy(policy)["adapted"],
                "started": [{"at": self.started}], "withdrawn": len(rows) if gone else 0,
                "converted": self.converted.get(policy, {}),
                "remarks": ["it may know the clips"] if policy == "route_idm" else [], "checks": {"dataset": {"remarks": self.checked}}}


@pytest.fixture
def decide(tmp_path, monkeypatch):
    import gate
    import run_suite

    def decide(terms, *what, version=1, **how):
        runs = Runs(tmp_path, *what, **how)
        runs.version = version
        monkeypatch.setattr(run_suite, "run", runs)
        decide.said, decide.seeds = [], runs.seeds
        done = gate.decide(terms, runs=str(tmp_path), say=decide.said.append)
        stored = json.loads((tmp_path / "gates" / "mine" / "verdict.json").read_text())
        expect(stored == {k: v for k, v in done.items() if k != "folder"}, "what is stored is not what is returned")
        return done, runs.asked
    return decide


def test_a_gate_goes_from_its_terms_to_a_verdict(written, decide):
    import suites

    terms = written(seeds=3)
    done, asked = decide(terms, {"constant_velocity": 0.8, ("constant_velocity", "synthetic-open"): 0.2}, checked=["could not tell: slope"])
    expect(done["verdict"] == "pass" and done["result"]["measure"] == "failed" and decide.seeds == [3] * 5, f"{done['why']} {decide.seeds}")
    expect([a[:2] for a in asked] == [("replay_human", "synthetic-closed"), ("constant_velocity", "synthetic-closed"),
                                      ("route_idm", "synthetic-open"), ("constant_velocity", "synthetic-open"),
                                      ("route_idm", "synthetic-closed")], f"{asked}")
    expect({a[0]: a[2] is not None for a in asked} == {"replay_human": False, "constant_velocity": False, "route_idm": True}, f"{asked}")
    expect(asked[4][2] == done["sha256"] and asked[2][3] == asked[3][3] == {"horizon_s": 4.0, "step_s": 0.5}, f"{asked}")
    expect(done["suite_sha256"] == suites.load("synthetic-closed")["sha256"] and done["runs"]["candidate"].endswith("--1"), f"{done['runs']}")
    expect([(x["aspect"], x["class"], x["drives"]) for x in done["classes"]] == [("all", "all", 60), *(
        ("situation", name, 12) for name in ("bend", "braking", "crossing", "lead", "standing"))], f"{done['classes']}")
    expect(len(done["scenes"]) == 60 and {x["fails"] for x in done["scenes"]} == {"baseline", "neither"}, f"{done['scenes'][0]}")
    expect(done["remarks"] == ["could not tell: slope", "route_idm: it may know the clips"] and not done["earlier"], f"{done['remarks']}")
    expect(done["release"] is None and not any("release" in line for line in decide.said), f"{decide.said}")


def test_a_verdict_repeats_where_its_suite_comes_from_and_what_makes_it_uncertain(written, decide, monkeypatch):
    import suites

    terms, load = written(), suites.load
    monkeypatch.setattr(suites, "load", lambda name: {**load(name), "note": suites.NO_DRIVES, "release": "2027-01"})
    done, _ = decide(terms, {"constant_velocity": 0.8})
    expect(done["verdict"] == "pass" and done["remarks"] == [suites.NO_DRIVES, "route_idm: it may know the clips"], f"{done['remarks']}")
    expect(done["release"] == "2027-01" and "constant_velocity on synthetic-closed of the Gold release 2027-01; measured" in
           "\n".join(decide.said), f"{decide.said}")


def test_policies_that_see_through_different_cameras_are_not_compared_as_policies(written, decide):
    """Images that are converted are worse than those a policy was trained on. Two versions of one policy get the same ones."""
    wide, narrow = ({"front": {"covered": share, "from": [{"camera": "front_wide"}]}} for share in (0.8, 1.0))
    says = "says which one drives better with the cameras of synthetic, not which one is the better policy"
    for converted, who in (({}, None), ({"route_idm": wide, "constant_velocity": wide}, None), ({"route_idm": wide}, "for route_idm. So"),
                           ({"constant_velocity": wide}, "for constant_velocity. So"),
                           ({"route_idm": wide, "constant_velocity": narrow}, "for route_idm and constant_velocity. So")):
        done, _ = decide(written(), {"constant_velocity": 0.8}, converted=converted)
        told = [remark for remark in done["remarks"] if "converted" in remark]
        expect(len(told) == (who is not None) and all(who in remark and says in remark for remark in told), f"{converted}: {told}")


def test_what_is_measured_depends_on_how_often_the_baseline_fails(written, decide):
    often, _ = decide(written(), {"constant_velocity": 0.10})
    expect(often["result"]["measure"] == "failed" and often["result"]["margin"] == 0.10, f"{often['result']}")
    rarely, _ = decide(written(), {"constant_velocity": 0.05}, version=2)
    expect(rarely["result"]["measure"] == "score" and rarely["result"]["margin"] == 0.05, f"{rarely['result']}")
    never, _ = decide(written(), {}, {("route_idm", "synthetic-closed"): 0.7}, version=3)
    expect(never["result"]["measure"] == "score" and never["verdict"] == "fail", f"{never['why']}")


def test_a_gate_stops_when_it_cannot_judge(written, decide):
    terms = written()
    broken, asked = decide(terms, {"replay_human": 0.10})
    expect(broken["verdict"] == "stopped" and "recorded driver fails in 6 of 60" in broken["why"] and len(asked) == 1, f"{broken['why']}")
    unfit, _ = decide(terms, {"replay_human": 0.05, "constant_velocity": 0.8})
    expect(unfit["verdict"] == "pass" and unfit["result"]["left_out"] == 3 and unfit["result"]["cases"] == 57, f"{unfit['result']}")
    behind, asked = decide(terms, {}, {"constant_velocity": 0.9, "route_idm": 0.5}, version=2)
    expect(behind["verdict"] == "stopped" and behind["screen"]["stops"] and len(asked) == 4 and "constant_velocity" in behind["why"], f"{behind['why']}")
    unfinished, _ = decide(terms, {}, version=3, incomplete=("route_idm",))
    expect(unfinished["verdict"] == "stopped" and "incomplete" in unfinished["why"] and unfinished["result"] is None, f"{unfinished['why']}")


def test_what_the_simulator_cannot_finish_counts_for_neither(written, decide):
    terms = written()
    done, asked = decide(terms, {"constant_velocity": 0.8}, never={"synthetic-closed": 3})
    expect(done["verdict"] == "pass" and done["result"]["cases"] == 57 == len(done["scenes"]) and len(asked) == 5, f"{done['why']} {done['result']}")
    expect("  recorded driver   fails in 0 of 60 cases, and the simulator cannot finish 3, which are left out" in decide.said, f"{decide.said}")
    expect([r for r in done["remarks"] if "simulator" in r] == ["the simulator cannot finish 3 of 60 cases, not even with the recorded driver, and nobody is "
                                                                "judged by them. It says of the first one: ValueError: it turns"], f"{done['remarks']}")
    # together with those that the recorded driver fails, they can be too many
    many, asked = decide(terms, {"replay_human": 0.02, "constant_velocity": 0.8}, never={"synthetic-closed": 3}, version=2)
    expect(many["verdict"] == "stopped" and len(asked) == 1 and "the recorded driver fails in 2 of 60 cases, and the simulator cannot finish 3: something is wrong"
           in many["why"], f"{many['why']}")


def test_two_runs_that_share_no_case_are_not_compared(written, decide, capsys):
    """Every clip of the suite has been withdrawn since the baseline ran."""
    import gate

    terms = written()
    done, asked = decide(terms, {"constant_velocity": 0.8}, withdrawn=("route_idm",))
    expect(done["verdict"] == "inconclusive" and done["why"] == "the two runs share no case" and len(asked) == 5, f"{done['why']}")
    expect(not done["screen"]["stops"] and not done["scenes"] and [(x["class"], x["drives"], x["says"]) for x in done["classes"]] == [
        (name, 0, "too few drives") for name in ("all", "bend", "braking", "crossing", "lead", "standing")], f"{done['classes']}")
    gate.report(terms, done)
    said = "\n".join(decide.said) + capsys.readouterr().out
    expect("open loop         the two runs share no case" in said and "INCONCLUSIVE" in said and "None" not in said, said)


def test_doing_well_in_open_loop_counts_for_nothing(written, decide):
    done, _ = decide(written(), {("route_idm", "synthetic-closed"): 0.9, "constant_velocity": 0.2, ("constant_velocity", "synthetic-open"): 0.9})
    expect(done["screen"]["verdict"] == "pass" and done["verdict"] == "fail", f"{done['why']}")


def test_terms_cannot_be_changed_afterwards(written, decide, tmp_path):
    import gate

    first, _ = decide(written(), {"constant_velocity": 0.8})
    registered = (tmp_path / "gates" / "mine" / "registered.json").read_text()
    again, _ = decide(written(question="worded better"), {"constant_velocity": 0.8})
    expect(again["sha256"] == first["sha256"] and again["registered_at"] == first["registered_at"], "the same terms are another gate")
    for change in ({"margin": {"failed": 0.15, "score": 0.05}}, {"measure": "score"}, {"seeds": 3}, {"baseline": "stationary"},
                   {"suite": "synthetic-images"}, {"screen": ...}, {"candidate": "reactive_idm"}):
        with pytest.raises(gate.GateError, match="registered on .* with other terms"):
            decide(written(**change), {})
    expect((tmp_path / "gates" / "mine" / "registered.json").read_text() == registered, "it has been overwritten")


def test_every_further_version_is_counted(written, decide):
    """Twenty versions of a policy that is too bad by the margin: one of them passes in up to 40% of the cases."""
    terms = written()
    first, _ = decide(terms, {"route_idm": 0.9, "constant_velocity": 0.2, ("route_idm", "synthetic-open"): 0.0}, version=1)
    same, _ = decide(terms, {"route_idm": 0.9, "constant_velocity": 0.2, ("route_idm", "synthetic-open"): 0.0}, version=1)
    expect(first["verdict"] == same["verdict"] == "fail" and not same["earlier"], f"{same['earlier']}")
    decide(terms, {}, version=2, incomplete=("route_idm",))     # nobody was judged
    third, _ = decide(terms, {"constant_velocity": 0.2}, version=3)
    expect(third["verdict"] == "pass" and [x["verdict"] for x in third["earlier"]] == ["fail"], f"{third['earlier']}")
    expect(any("has judged 1 other version" in r for r in third["remarks"]), f"{third['remarks']}")


def test_a_gate_that_could_not_decide_anything_is_refused(written, evaluation):
    import gate
    import run_suite

    for change, why in (({"suite": "synthetic-open"}, "is an open-loop suite"), ({"screen": "synthetic-closed"}, "has to be an open-loop suite"),
                        ({"margin": {"failed": 0.3, "score": 0.05}}, "at most 0.2"), ({"margin": {"failed": 0.1}}, "the margin for 'score' is None"),
                        ({"margin": {"failed": 0.0, "score": 0.05}}, "above 0"), ({"seeds": 0}, "0 seeds"), ({"measure": "nice"}, "'nice' is not"),
                        ({"margins": 1}, "no field is called"), ({"baseline": ...}, "'baseline' is missing")):
        with pytest.raises(gate.GateError, match=why):
            written(**change)
    written(measure="failed", margin={"failed": 0.1})           # the other margin is not needed then
    with pytest.raises(run_suite.RunError, match="image_follower cannot run on synthetic-closed"):
        written(candidate="image_follower")
    with pytest.raises(gate.GateError, match="no gate"):
        gate.load("nobody")
    for name in gate.names():                                   # those in the repository
        gate.load(name)


def test_the_exit_code_tells_the_verdict_from_a_crash(written, tmp_path, monkeypatch, capsys):
    import gate
    import run_suite

    written()
    command = [str(tmp_path / "mine.yaml"), "--runs", str(tmp_path)]
    def ends(fails, *more, **how):
        monkeypatch.setattr(run_suite, "run", Runs(tmp_path, fails, **how))
        with pytest.raises(SystemExit) as end:
            gate.main([*command, *more])
        return end.value.code

    passing, failing = {"constant_velocity": 0.8}, {("route_idm", "synthetic-closed"): 0.9}
    expect(ends(passing) == 0 and "PASS: route_idm against constant_velocity" in capsys.readouterr().out, "pass")
    codes = [ends(failing), ends({}, incomplete=("replay_human",))]
    expect(len({0, 1, 2, *codes}) == 5, f"{codes} mean something else already")
    expect(ends(failing, "--expect", "fail") == 0 and ends(passing, "--expect", "fail") == 1, "--expect")
    def crash(*a, **k):
        raise RuntimeError("AlpaSim has stopped")
    monkeypatch.setattr(run_suite, "run", crash)
    for more in ([], ["--expect", "fail"]):
        with pytest.raises(SystemExit) as end:
            gate.main([*command, *more])
        expect(end.value.code == 2 and "AlpaSim has stopped" in capsys.readouterr().err, "a crash looks like a verdict")
