"""Runs, rollouts and verdicts are landed one by one: what is landed again changes its own rows and no others."""
import json
import os
import shutil
import sys

import pytest

from .contracts import LAKEHOUSE, expect

pytest.importorskip("pyspark.sql")
from .test_run_suite import CLIPS, driven, fake_drives, pretend, suite  # noqa: E402,F401  (fixtures)
from .test_suites import _release  # noqa: E402

NAMESPACE = "audit.eval_"


@pytest.fixture
def lakehouse(iceberg, tmp_path, monkeypatch):
    """Tables of their own for this test, and `land`: lands what is in the folder `runs`."""
    import types
    from uuid import uuid4

    from nvidia_ingestion import land_runs

    spark, cfg = iceberg
    namespace = NAMESPACE + uuid4().hex[:12]
    episodes = f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}.episode"

    def land(**how):
        return land_runs.land_runs(spark, namespace, str(tmp_path / "runs"), episodes=episodes, **how)

    def rows(table):
        return sorted((r.asDict() for r in spark.table(f"{namespace}.{table}").collect()), key=str)

    def commits(table):
        return spark.table(f"{namespace}.{table}.snapshots").count()

    return types.SimpleNamespace(spark=spark, cfg=cfg, namespace=namespace, episodes=episodes, land=land, rows=rows,
                                 commits=commits, runs=str(tmp_path / "runs"))


@pytest.fixture
def three_runs(lakehouse, suite, driven, pretend):  # noqa: F811
    """Two open-loop runs and one in closed loop."""
    import run_suite

    pretend()
    return {name: run_suite.run(on, name.split()[0], runs=lakehouse.runs) for name, on in (
        ("replay_human", suite), ("constant_velocity", suite), ("constant_velocity closed", driven))}


def test_what_is_landed_is_what_was_run(lakehouse, three_runs, suite, driven):  # noqa: F811
    landed = lakehouse.land()
    expect(sorted(landed) == sorted(r["run_id"] for r in three_runs.values()), f"{landed}")
    runs = {r["run_id"]: r for r in lakehouse.rows("run")}
    decisions = {(r["run_id"], r["episode_id"], r["seed"]): r for r in lakehouse.rows("decision")}
    rollouts = {(r["run"], r["episode_id"], int(r["rollout"])): r for r in lakehouse.rows("rollout")}
    expect((len(runs), len(decisions), len(rollouts)) == (3, 30, 5), f"{len(runs)} {len(decisions)} {len(rollouts)}")
    for run in three_runs.values():
        row = runs[run["run_id"]]
        expect((row["policy"], row["suite_sha256"], row["cases"], row["failed"], row["finished_at"])
               == (run["policy"], run["suite_sha256"], run["cases"], run["summary"]["failed"], run["finished_at"]), f"{row}")
        expect(json.loads(row["record"]) == {k: v for k, v in run.items() if k not in ("folder", "rows")}, "the record is another one")
        for case in run["rows"]:
            which = run["run_id"], case["episode_id"], case["seed"]
            if run["level"] == "open_loop":
                expect(decisions[which] == {k: v for k, v in case.items() if k != "level"}, f"{decisions[which]} {case}")
                continue
            there = rollouts[which]
            expect(all(there[k] == case[k] for k in ("clip_id", "policy", "outcome", "failed", "score", "path", "dist_m", "takeover_us")), f"{there}")
            expect((there["simulator"], there["serving_mode"], there["seed"], there["score_ttc"])
                   == ("alpasim", "closedloop-tracks", case["policy_seed"], case["ttc"]), f"{there}")
            expect(there["condition"] is None and "ttc" not in there, "a condition nobody has worked out")
    expect(len({r["rollout_key"] for r in rollouts.values()}) == 5, "keys are used twice")
    expect({r["suite"]: (r["cases"], r["clips"]) for r in lakehouse.rows("suite")} == {"five": (15, 5), "driven": (5, 5)}, "suites")
    expect({(r["suite_sha256"], r["episode_id"]) for r in lakehouse.rows("suite_case")}
           == {(s["sha256"], c["episode_id"]) for s in (suite, driven) for c in s["cases"]}, "cases")
    expect({r["policy"]: json.loads(r["sheet"])["name"] for r in lakehouse.rows("policy")}
           == {"replay_human": "replay_human", "constant_velocity": "constant_velocity"}, "policies")


def test_nothing_that_a_suite_says_is_left_behind(lakehouse, evaluation, pretend):
    import run_suite
    import suites
    from nvidia_ingestion.land_runs import SUITE, SUITE_CASE
    from scenario import ClipInfo
    from synthetic import SyntheticAdapter

    class NoDrives(SyntheticAdapter):
        def clip_info(self, clip_id):
            return ClipInfo()

    pretend()
    release = _release({clip: None if clip == "bend-05" else 11_000_000 for clip in CLIPS}, {"lead-02": None})
    built = {level: suites.build(NoDrives(), level, level, "gold", release=release, draw=4) for level in ("open_loop", "closed_loop_tracks")}
    for suite in built.values():
        run_suite.run(suite, "replay_human", runs=lakehouse.runs)
        unknown = set(suite) - {"name", "sha256"} - set(SUITE), set(suite["cases"][0]) - set(SUITE_CASE)
        expect(unknown == (set(), set()), f"eval.suite and eval.suite_case have no columns for {unknown}")
    lakehouse.land()
    rows, cases = {r["suite"]: r for r in lakehouse.rows("suite")}, {r["episode_id"]: r for r in lakehouse.rows("suite_case")}
    for name, suite in built.items():
        told = {k: v for k, v in suite.items() if k not in ("name", "sha256", "clips", "cases", "left_out")}
        expect({k: rows[name][k] for k in told} == told and told["release_sha256"] == release["sha256"]
               and told["note"] == suites.NO_DRIVES, f"{rows[name]}, not {told}")
        expect(all({k: cases[case["episode_id"]][k] for k in case} == case for case in suite["cases"]), f"{name}: {cases}")


def test_landing_a_run_again_changes_only_its_own_rows(lakehouse, three_runs, suite, driven, monkeypatch):  # noqa: F811
    import evaluator
    import run_suite

    tables = ("run", "decision", "rollout", "suite", "suite_case", "policy")
    lakehouse.land()
    before = {t: lakehouse.rows(t) for t in tables}
    expect(lakehouse.land(again=True) and {t: lakehouse.rows(t) for t in tables} == before, "landing twice is not landing once")
    commits = {t: lakehouse.commits(t) for t in tables}
    expect(lakehouse.land() == [] and {t: lakehouse.commits(t) for t in tables} == commits, "what is there was landed again")

    for name, table, key, on in (("constant_velocity", "decision", "run_id", suite), ("constant_velocity closed", "rollout", "run", driven)):
        old = three_runs[name]
        shutil.rmtree(old["folder"])
        with monkeypatch.context() as m:
            real = evaluator.judged
            m.setattr(evaluator, "judged", lambda row: {**real(row), "score": 0.125})
            m.setattr(run_suite.provenance, "now", lambda: "2027-01-01T00:00:00Z")
            new = run_suite.run(on, "constant_velocity", runs=lakehouse.runs)
        expect(new["run_id"] == old["run_id"], "test setup")
        expect(lakehouse.land() == [old["run_id"]], "a repeated run is not noticed, or others are landed as well")
        after = lakehouse.rows(table)
        mine = [r for r in after if r[key] == old["run_id"]]
        expect(len(mine) == old["cases"] and {r["score"] for r in mine} == {0.125}, f"{mine}")
        expect([r for r in after if r[key] != old["run_id"]] == [r for r in before[table] if r[key] != old["run_id"]], "rows of another run changed")
        runs = {r["run_id"]: r for r in lakehouse.rows("run")}
        expect(len(runs) == len(lakehouse.rows("run")) == 3 and runs[old["run_id"]]["score"] == 0.125, "the run itself")


def test_a_run_that_is_not_complete_is_left_out(lakehouse, three_runs, capsys):
    folder = three_runs["replay_human"]["folder"]
    with open(os.path.join(folder, "run.json")) as fh:
        record = json.load(fh)
    os.remove(os.path.join(folder, "cases.parquet"))
    with open(os.path.join(folder, "run.json"), "w") as fh:
        json.dump({**record, "complete": False}, fh)
    expect(len(lakehouse.land()) == 2 and f"left out: {record['run_id']}" in capsys.readouterr().out, "nobody hears of it")
    expect(record["run_id"] not in {r["run_id"] for r in lakehouse.rows("run") + lakehouse.rows("decision")}, "half a run has been landed")


def test_a_landing_that_was_stopped_is_completed(lakehouse, three_runs, monkeypatch):
    from nvidia_ingestion import land_runs

    real = land_runs.land

    def stops(spark, table, rows, key):
        if table.endswith(".run"):
            raise ConnectionError("the catalog is gone")
        real(spark, table, rows, key)

    with monkeypatch.context() as m:
        m.setattr(land_runs, "land", stops)
        with pytest.raises(ConnectionError):
            lakehouse.land()
    expect(len(lakehouse.rows("decision")) == 30 and not lakehouse.spark.catalog.tableExists(f"{lakehouse.namespace}.run"),
           "a run is there before its cases")
    expect(len(lakehouse.land()) == 3 and len(lakehouse.rows("decision")) == 30 and len(lakehouse.rows("rollout")) == 5, "missing or doubled")


@pytest.fixture
def rollout_file(lakehouse, tmp_path, monkeypatch):
    """Lands rollouts found on disk with build_rollout_table.py: {(simulator, run): [outcome, ...]}."""
    pd = pytest.importorskip("pandas")
    from nvidia_ingestion import build_rollout_table as job

    monkeypatch.setenv("SPARK_CATALOG_NAME", lakehouse.cfg.spark_catalog_name)
    monkeypatch.setenv("NVIDIA_NS_GOLD", lakehouse.cfg.nvidia.namespace_gold)
    monkeypatch.setattr(job, "build_spark_session", lambda *a, **k: lakehouse.spark)
    monkeypatch.setattr(sys, "argv", ["build_rollout_table.py", "--input", str(tmp_path / "rollouts.parquet"),
                                      "--namespace", lakehouse.namespace.split(".")[1]])
    lakehouse.spark.createDataFrame(
        [("one:nurec:x", "one", "night|none|closedloop-nurec", "night", "nurec_scene"),
         ("lead-01:decision:1:s", "lead-01", "day|none|openloop-mfpdms", "day", "decision_window"),
         ("lead-01:decision:2:s", "lead-01", "day|none|openloop-mfpdms", "day", "decision_window")],
        "episode_id string, clip_id string, scenario_id string, condition string, kind string").writeTo(lakehouse.episodes).create()

    def write(runs, **more):
        rows = [{"rollout_key": f"{simulator}:{run}:{k}", "simulator": simulator, "run": run, "clip_id": "one", "episode_id": "one:nurec:x",
                 "serving_mode": "closedloop-nurec", "policy": "vavam", "rollout": str(k), "seed": None, "twin": None, "outcome": outcome,
                 "failed": outcome != "clean", "dist_m": 10.0, "ttc": 0.5, "collected_at": "2026-12-27T00:00:00", **more}
                for (simulator, run), outcomes in runs.items() for k, outcome in enumerate(outcomes)]
        df = pd.DataFrame(rows)
        for column, kind in (("seed", "Int64"), ("failed", "boolean")):
            df[column] = df[column].astype(kind)
        df.to_parquet(tmp_path / "rollouts.parquet", index=False)

    def land(runs, **more):
        write(runs, **more)
        job.main()
        return {(r["simulator"], r["run"], r["rollout"]): r for r in lakehouse.rows("rollout")}
    land.write = write
    return land


def test_rollouts_from_the_disk_and_from_runs_share_a_table(lakehouse, three_runs, rollout_file):
    first = rollout_file({("alpasim", "june"): ["clean", "collision"], ("hugsim", "june"): ["clean"]})
    expect(len(first) == 3 and {r["condition"] for r in first.values()} == {"night"}, f"{first}")
    lakehouse.land()
    ours = {r["episode_id"]: r for r in lakehouse.rows("rollout") if r["suite"]}
    expect(len(ours) == 5 and len(lakehouse.rows("rollout")) == 8, "missing or doubled")
    expect({v["clip_id"]: v["condition"] for v in ours.values()} == {c: "day" if c == "lead-01" else None for c in CLIPS}, "conditions")

    # One run of the file has another result, one is new, and one is in it no longer.
    second = rollout_file({("alpasim", "june"): ["collision"], ("alpasim", "july"): ["clean"]}, twin="a twin")
    expect({k: r["outcome"] for k, r in second.items() if r["suite"] is None} == {
        ("alpasim", "june", "0"): "collision", ("alpasim", "july", "0"): "clean", ("hugsim", "june", "0"): "clean"}, f"{second}")
    expect(second["alpasim", "july", "0"]["twin"] == "a twin" and second["hugsim", "june", "0"]["twin"] is None, "a column that was empty at first")
    expect({r["episode_id"]: r for r in lakehouse.rows("rollout") if r["suite"]} == ours, "the rows of land_runs.py have changed")


def test_a_table_of_the_time_before_takes_new_runs(lakehouse, three_runs, rollout_file, tmp_path):
    """Until 2026-12-27 build_rollout_table.py wrote the table anew each time, with whatever type the file had."""
    rollout_file.write({("alpasim", "june"): ["clean"]})
    spark, table = lakehouse.spark, f"{lakehouse.namespace}.rollout"
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {lakehouse.namespace}")
    old = spark.read.parquet(str(tmp_path / "rollouts.parquet"))
    old.withColumn("seed", old.seed.cast("double")).drop("ttc", "twin").writeTo(table).tableProperty("format-version", "2").create()
    lakehouse.land()
    rows = {r["rollout_key"]: r for r in lakehouse.rows("rollout")}
    seeds = {r["episode_id"]: r["policy_seed"] for r in three_runs["constant_velocity closed"]["rows"]}
    expect(len(rows) == 6 and {r["episode_id"]: int(r["seed"]) for r in rows.values() if r["suite"]} == seeds, f"{rows}")
    expect(rows["alpasim:june:0"]["outcome"] == "clean" and rows["alpasim:june:0"]["score"] is None, "the old row")


def test_a_table_from_before_a_column_was_added_gets_it(lakehouse, three_runs):
    """Until 2026-12-28 nobody recorded how much of a policy's own view its images covered."""
    import shutil

    import pyarrow as pa
    import pyarrow.parquet as pq

    before, since = three_runs["replay_human"], three_runs["constant_velocity"]
    for run, change in ((before, lambda t: t.drop(["covered"])), (since, lambda t: t.set_column(t.schema.get_field_index("covered"), "covered", pa.array([0.75] * len(t))))):
        path = f"{run['folder']}/cases.parquet"
        table = change(pq.read_table(path))
        pq.write_table(table, path)
    aside = lakehouse.runs + "-aside"
    shutil.move(since["folder"], aside)
    lakehouse.land()
    expect("covered" not in lakehouse.rows("decision")[0], "the table has the column already")
    shutil.move(aside, since["folder"])
    lakehouse.land()
    got = {(r["run_id"], r["covered"]) for r in lakehouse.rows("decision")}
    expect(got == {(before["run_id"], None), (since["run_id"], 0.75)}, f"{got}")


def test_a_value_that_a_column_cannot_hold_is_not_landed(lakehouse):
    from nvidia_ingestion.table_updates import land

    spark, table = lakehouse.spark, f"{lakehouse.namespace}.small"
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {lakehouse.namespace}")
    land(spark, table, spark.createDataFrame([("a", 1), ("b", 2)], "k string, v int"), "k")
    land(spark, table, spark.createDataFrame([("b", 2 ** 40)], "k string, v bigint"), "k")
    expect({r["k"]: r["v"] for r in lakehouse.rows("small")} == {"a": 1, "b": 2 ** 40}, "a wider number")
    with pytest.raises(ValueError, match="would change in it"):
        land(spark, table, spark.createDataFrame([("a", 0.5)], "k string, v double"), "k")
    expect({r["k"]: r["v"] for r in lakehouse.rows("small")} == {"a": 1, "b": 2 ** 40}, "0.5 has become 0")


def test_verdicts_are_kept_version_by_version(lakehouse, evaluation, monkeypatch, tmp_path):
    """From the terms without a verdict to the second version of the candidate."""
    import yaml

    import gate
    import run_suite
    from .test_gate import TERMS, Runs

    (tmp_path / "mine.yaml").write_text(yaml.safe_dump(TERMS))
    terms, folder = gate.load(str(tmp_path / "mine.yaml")), os.path.join(lakehouse.runs, "gates", "mine")
    gate.register(terms, folder)
    lakehouse.land()
    row, = lakehouse.rows("gate")
    expect((row["gate"], row["verdict"], row["measure"], row["margin"], row["candidate"]) == ("mine", None, "auto", None, "route_idm"), f"{row}")
    expect(json.loads(row["terms"]) == terms and row["registered_at"], "what was registered")

    for version, fails in ((1, {("route_idm", "synthetic-closed"): 0.9, "constant_velocity": 0.2}), (2, {"constant_velocity": 0.2})):
        runs = Runs(tmp_path / "runs", fails)
        runs.version = version
        monkeypatch.setattr(run_suite, "run", runs)
        done = gate.decide(terms, runs=lakehouse.runs, say=lambda text: None)
        lakehouse.land()
    rows = {r["candidate_run"]: r for r in lakehouse.rows("gate")}
    expect({k: r["verdict"] for k, r in rows.items()} == {"synthetic-closed--route_idm--1": "fail", "synthetic-closed--route_idm--2": "pass"}, f"{rows}")
    second, result = rows["synthetic-closed--route_idm--2"], done["result"]
    expect((second["measure"], second["margin"], second["worse_by"], [second["low"], second["high"]], second["drives"])
           == ("failed", 0.10, result["worse_by"], result["interval"], 60), f"{second}")
    expect(rows["synthetic-closed--route_idm--1"]["low"] > 0 and json.loads(second["record"])["runs"] == done["runs"], "the first verdict lost its numbers")


def test_the_query_in_the_readme_finds_the_clips_that_only_the_candidate_fails(lakehouse, pretend, tmp_path):  # noqa: F811
    import re

    import yaml

    import gate
    import suites
    from nvidia_ingestion.release_gold import CLIP
    from nvidia_ingestion.table_updates import frame
    from synthetic import SyntheticAdapter

    from .test_gate import TERMS

    pretend()
    release = _release({"bend-05": None, "braking-02": None, "crossing-04": None}, {"lead-01": None, "standing-03": None})
    driven = suites.build(SyntheticAdapter(), "driven", "closed_loop_tracks", "all", release=release)
    (tmp_path / "mine.yaml").write_text(yaml.safe_dump({
        **TERMS, "suite": suites.save(driven, str(tmp_path)), "baseline": "replay_human", "candidate": "constant_velocity",
        "measure": "failed", "screen": None}))
    done = gate.decide(gate.load(str(tmp_path / "mine.yaml")), runs=lakehouse.runs, say=lambda text: None)
    expect(done["result"]["drives"] == 5 and done["verdict"] == "inconclusive", f"{done}")
    lakehouse.land()
    gold = f"{lakehouse.cfg.spark_catalog_name}.{lakehouse.cfg.nvidia.namespace_gold}"
    # the same clips have other scores in another release
    frame(lakehouse.spark, [{**clip, "release": name, "traffic": traffic} for name, traffic in (("2027-01", 0.75), ("2027-02", 0.25))
                            for clip in release["clips"] if clip["clip_id"] != "standing-03"], CLIP).writeTo(f"{gold}.release_clip").create()
    query, = re.findall(r"```sql\n(.*?)```", (LAKEHOUSE / "evaluation/README.md").read_text(), re.S)
    rows = lakehouse.spark.sql(query.replace("iceberg.eval.", lakehouse.namespace + ".").replace("iceberg.nvidia_gold.", gold + ".")
                                    .replace("my-gate", "mine")).collect()
    expect([tuple(r) for r in rows] == [
        ("bend-05", "bend", "off-road", 0.75, 0.1), ("braking-02", "braking", "collision", 0.75, 0.1),
        ("crossing-04", "crossing", "collision", 0.75, 0.1), ("standing-03", "standing", "collision", None, None)], f"{rows}")
