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
    parts = {(r["run_id"], r["aspect"], r["class"]): r for r in lakehouse.rows("run_class")}
    expect(len(parts) == 18 and all({k: parts[run["run_id"], part["aspect"], part["class"]][k] for k in part} == part
                                    for run in three_runs.values() for part in run["classes"]), f"{parts}")
    expect(all((r["policy"], r["suite_sha256"]) == (runs[r["run_id"]]["policy"], runs[r["run_id"]]["suite_sha256"]) for r in parts.values()), "of which run")


def test_nothing_that_a_suite_says_is_left_behind(lakehouse, evaluation, pretend):
    import run_suite
    import suites
    from nvidia_ingestion.land_runs import SUITE, SUITE_CASE
    from scenario import ClipInfo
    from synthetic import SyntheticAdapter

    class NoDrives(SyntheticAdapter):
        def clip_info(self, clip_id):
            return ClipInfo(recorded_at="2026-06-15T12:00:00" if clip_id == "bend-05" else None)

    pretend()
    release = _release({clip: None if clip == "bend-05" else 11_000_000 for clip in CLIPS}, {"lead-02": None})
    built = {level: suites.build(NoDrives(), level, level, "gold", release=release, draw=5) for level in ("open_loop", "closed_loop_tracks")}
    built["found"] = suites.build(NoDrives(), "found", "open_loop", "gold", release=release, draw=2, discovery=True)
    for suite in built.values():
        run_suite.run(suite, "replay_human", runs=lakehouse.runs)
        of_clips = {k for about in suite["clips"].values() for k in about}
        unknown = set(suite) - {"name", "sha256"} - set(SUITE), {*suite["cases"][0], *of_clips} - {"drive", "content"} - set(SUITE_CASE)
        expect(unknown == (set(), set()) and {"traffic", "perception"} <= of_clips, f"eval.suite and eval.suite_case have no columns for {unknown}")
    lakehouse.land()
    rows, cases = {r["suite"]: r for r in lakehouse.rows("suite")}, {r["episode_id"]: r for r in lakehouse.rows("suite_case")}
    for name, suite in built.items():
        told = {k: v for k, v in suite.items() if k not in ("name", "sha256", "clips", "cases", "left_out")}
        expect({k: rows[name][k] for k in told} == told and told["release_sha256"] == release["sha256"]
               and told["note"] == suites.NO_DRIVES, f"{rows[name]}, not {told}")
        expect(all({k: cases[case["episode_id"]][k] for k in case} == case for case in suite["cases"]), f"{name}: {cases}")
        for case in suite["cases"]:
            about, row = suite["clips"][case["clip_id"]], cases[case["episode_id"]]
            expect((row["drive_id"], row["clip_sha256"]) == (about["drive"], about["content"])
                   and all(row[k] == about.get(k) for k in ("situation", "condition", "traffic", "perception")), f"{row} {about}")


def test_landing_a_run_again_changes_only_its_own_rows(lakehouse, three_runs, suite, driven, monkeypatch):  # noqa: F811
    import evaluator
    import run_suite

    tables = ("run", "run_class", "decision", "rollout", "suite", "suite_case", "policy")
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


@pytest.fixture
def stopped_before(lakehouse, monkeypatch):
    """stopped_before(table): land, but lose the catalog when it is this table's turn."""
    from nvidia_ingestion import land_runs

    real = land_runs.land

    def stopped_before(last):
        def land(spark, table, *more):
            if table == f"{lakehouse.namespace}.{last}":
                raise ConnectionError("the catalog is gone")
            real(spark, table, *more)

        with monkeypatch.context() as m:
            m.setattr(land_runs, "land", land)
            with pytest.raises(ConnectionError):
                lakehouse.land()
    return stopped_before


def test_a_landing_that_was_stopped_is_completed(lakehouse, three_runs, stopped_before):
    stopped_before("run")
    expect(len(lakehouse.rows("decision")) == 30 and len(lakehouse.rows("run_class")) == 18
           and not lakehouse.spark.catalog.tableExists(f"{lakehouse.namespace}.run"), "a run is there before its cases")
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


def test_a_run_that_gets_its_classes_later_is_landed_again(lakehouse, three_runs):
    """run_suite.py adds them to an older run when it reads it, and nothing else about it changes."""
    path = os.path.join(three_runs["replay_human"]["folder"], "run.json")
    with open(path) as fh:
        record = json.load(fh)
    with open(path, "w") as fh:
        json.dump({k: v for k, v in record.items() if k != "classes"}, fh)
    expect(len(lakehouse.land()) == 3 and len(lakehouse.rows("run_class")) == 12, "a run without classes")
    expect(lakehouse.land() == [], "it is landed each time")
    with open(path, "w") as fh:
        json.dump(record, fh)
    expect(lakehouse.land() == [record["run_id"]] and len(lakehouse.rows("run_class")) == 18 and lakehouse.land() == [], "its classes are not noticed")


def test_every_table_is_there_from_the_first_landing(lakehouse):
    """So a dashboard finds what it asks for, even if nothing has run yet."""
    from nvidia_ingestion.land_runs import TABLES

    os.makedirs(lakehouse.runs)
    expect(lakehouse.land() == [], "test setup")
    for table, columns in TABLES.items():
        there = {f.name: f.dataType.simpleString() for f in lakehouse.spark.table(f"{lakehouse.namespace}.{table}").schema}
        expect(there == columns and not lakehouse.rows(table), f"{table}: {there}")


def test_the_light_of_a_drive_is_the_one_that_its_suite_names(lakehouse, driven, pretend):  # noqa: F811
    """As in the classes of the run. nvidia_gold.episode is only asked about the other clips."""
    import run_suite
    import suites

    pretend()
    other = CLIPS[1]
    named = {**driven["clips"], "lead-01": {**driven["clips"]["lead-01"], "condition": "night"}}
    suite = {**{k: v for k, v in driven.items() if k != "sha256"}, "name": "named", "clips": named}
    run_suite.run({**suite, "sha256": suites._hash(suite)}, "replay_human", runs=lakehouse.runs)
    lakehouse.spark.createDataFrame([("a", "lead-01", "day"), ("b", other, "dawn_dusk")], "episode_id string, clip_id string, condition string") \
        .writeTo(lakehouse.episodes).create()
    lakehouse.land()
    expect(other != "lead-01" and {r["clip_id"]: r["condition"] for r in lakehouse.rows("rollout")}
           == {**dict.fromkeys(CLIPS), "lead-01": "night", other: "dawn_dusk"}, f"{lakehouse.rows('rollout')}")
    expect({(r["class"], r["drives"]) for r in lakehouse.rows("run_class") if r["aspect"] == "condition"} == {("night", 1), ("not known", 4)}, "classes")


def test_verdicts_are_kept_version_by_version(lakehouse, evaluation, monkeypatch, tmp_path):
    """From the terms without a verdict to the second version of the candidate."""
    import yaml

    import gate
    import registered
    import run_suite
    from .test_gate import TERMS, Runs

    (tmp_path / "mine.yaml").write_text(yaml.safe_dump(TERMS))
    terms, folder = gate.load(str(tmp_path / "mine.yaml")), os.path.join(lakehouse.runs, "gates", "mine")
    registered.register(terms, folder, "gate")
    lakehouse.land()
    row, = lakehouse.rows("gate")
    expect((row["gate"], row["verdict"], row["measure"], row["margin"], row["candidate"]) == ("mine", None, "auto", None, "route_idm"), f"{row}")
    expect(json.loads(row["terms"]) == terms and row["registered_at"] and row["latest"], "what was registered")

    verdicts = []
    for version, fails in ((1, {("route_idm", "synthetic-closed"): 0.9, "constant_velocity": 0.2}), (2, {"constant_velocity": 0.2})):
        runs = Runs(tmp_path / "runs", fails)
        runs.version = version
        monkeypatch.setattr(run_suite, "run", runs)
        verdicts.append(gate.decide(terms, runs=lakehouse.runs, say=lambda text: None))
        lakehouse.land()
    done = verdicts[-1]
    rows = {r["candidate_run"]: r for r in lakehouse.rows("gate")}
    expect({k: r["verdict"] for k, r in rows.items()} == {"synthetic-closed--route_idm--1": "fail", "synthetic-closed--route_idm--2": "pass"}, f"{rows}")
    second, result = rows["synthetic-closed--route_idm--2"], done["result"]
    expect((second["measure"], second["margin"], second["worse_by"], [second["low"], second["high"]], second["drives"])
           == ("failed", 0.10, result["worse_by"], result["interval"], 60), f"{second}")
    expect(rows["synthetic-closed--route_idm--1"]["low"] > 0 and json.loads(second["record"])["runs"] == done["runs"], "the first verdict lost its numbers")
    expect(second["latest"] is True and rows["synthetic-closed--route_idm--1"]["latest"] is False and "scenes" not in json.loads(second["record"]), "the latest")

    parts, scenes = lakehouse.rows("gate_class"), lakehouse.rows("gate_scene")
    expect(len(parts) == 2 * 6 and len(scenes) == 2 * 60, f"{len(parts)} {len(scenes)}")
    for verdict in verdicts:
        which = verdict["runs"]["candidate"], verdict["runs"]["baseline"], verdict is done
        mine = {(r["aspect"], r["class"]): r for r in parts if (r["candidate_run"], r["baseline_run"], r["latest"]) == which}
        for part in verdict["classes"]:
            row = mine.pop((part["aspect"], part["class"]))
            columns = ("gate", "says", "position", "drives", "cases", "worse_by", "low", "high", "candidate_value", "baseline_value", "margin")
            expect([row[k] for k in columns] == ["mine", *(part[k] for k in ("says", "position", "drives", "cases", "worse_by")), *part["interval"],
                                                 part["candidate"], part["baseline"], verdict["result"]["margin"]], f"{row} {part}")
        there = {r["episode_id"]: r for r in scenes if (r["candidate_run"], r["baseline_run"], r["latest"]) == which}
        expect(not mine and len(there) == len(verdict["scenes"]) == 60, f"{mine} {len(there)}")
        for scene in verdict["scenes"]:
            row = there[scene["episode_id"]]
            expect(all(row[k] == scene[k] for k in ("clip_id", "drive_id", "takeover_us", "fails", "worse_by", "situation", "condition", "traffic")), f"{row}")
            expect(all(row[f"{who}_{k}"] == v for who in ("candidate", "baseline") for k, v in scene[who].items()), f"{row} {scene}")
            expect((row["traffic_class"], row["perception_class"], row["measure"]) == ("not known", "not known", verdict["result"]["measure"]), f"{row}")

    # What has not changed is not landed again. What was landed before there were scenes gets them.
    tables = ("gate", "gate_class", "gate_scene")
    commits = {t: lakehouse.commits(t) for t in tables}
    lakehouse.land()
    expect({t: lakehouse.commits(t) for t in tables} == commits, "the same verdicts are landed each time")
    lakehouse.spark.sql(f"ALTER TABLE {lakehouse.namespace}.gate DROP COLUMN latest")
    lakehouse.spark.sql(f"DROP TABLE {lakehouse.namespace}.gate_scene")
    lakehouse.land()
    expect({r["candidate_run"]: r["latest"] for r in lakehouse.rows("gate")} == {k: k.endswith("--2") for k in rows}
           and len(lakehouse.rows("gate_scene")) == 120, "a table that is older than the classes")


def test_a_verdict_that_is_there_has_its_scenes(lakehouse, evaluation, monkeypatch, tmp_path):
    import yaml

    import gate
    import run_suite
    from nvidia_ingestion import land_runs
    from .test_gate import TERMS, Runs

    (tmp_path / "mine.yaml").write_text(yaml.safe_dump(TERMS))
    monkeypatch.setattr(run_suite, "run", Runs(tmp_path / "runs", {"constant_velocity": 0.8}))
    gate.decide(gate.load(str(tmp_path / "mine.yaml")), runs=lakehouse.runs, say=lambda text: None)
    real = land_runs.land

    def stops(spark, table, *more):
        if table.endswith(".gate"):
            raise ConnectionError("the catalog is gone")
        real(spark, table, *more)

    with monkeypatch.context() as m:
        m.setattr(land_runs, "land", stops)
        with pytest.raises(ConnectionError):
            lakehouse.land()
    expect(len(lakehouse.rows("gate_scene")) == 60 and not lakehouse.spark.catalog.tableExists(f"{lakehouse.namespace}.gate"), "the verdict came first")
    lakehouse.land()
    expect(len(lakehouse.rows("gate_scene")) == 60 and len(lakehouse.rows("gate")) == 1, "missing or doubled")

    # Decided anew by an older version of gate.py: the rows of the verdict before must not stay
    path = os.path.join(lakehouse.runs, "gates", "mine", "verdict.json")
    with open(path) as fh:
        verdict = json.load(fh)
    with open(path, "w") as fh:
        json.dump({**{k: v for k, v in verdict.items() if k not in ("classes", "scenes")}, "finished_at": "2027-01-01T00:00:00Z"}, fh)
    lakehouse.land()
    expect((len(lakehouse.rows("gate")), lakehouse.rows("gate_class"), lakehouse.rows("gate_scene")) == (1, [], []), "rows of a verdict that is gone")


def test_the_query_in_the_readme_finds_the_clips_that_only_the_candidate_fails(lakehouse, pretend, tmp_path):  # noqa: F811
    import re

    import yaml

    import gate
    import suites
    from synthetic import SyntheticAdapter

    from .test_gate import TERMS

    pretend()
    release = _release({"bend-05": None, "braking-02": None, "crossing-04": None}, {"lead-01": None, "standing-03": None})
    traffic = {"bend-05": 0.2, "braking-02": 0.9, "crossing-04": 0.7, "lead-01": 0.1, "standing-03": 0.8}
    for clip in release["clips"]:
        clip["traffic"] = traffic[clip["clip_id"]]
    driven = suites.build(SyntheticAdapter(), "driven", "closed_loop_tracks", "all", release=release)
    (tmp_path / "mine.yaml").write_text(yaml.safe_dump({
        **TERMS, "suite": suites.save(driven, str(tmp_path)), "baseline": "replay_human", "candidate": "constant_velocity",
        "measure": "failed", "screen": None}))
    done = gate.decide(gate.load(str(tmp_path / "mine.yaml")), runs=lakehouse.runs, say=lambda text: None)
    expect(done["result"]["drives"] == 5 and done["verdict"] == "inconclusive", f"{done}")
    lakehouse.land()
    query, = re.findall(r"```sql\n(.*?)```", (LAKEHOUSE / "evaluation/README.md").read_text(), re.S)
    rows = lakehouse.spark.sql(query.replace("iceberg.eval.", lakehouse.namespace + ".").replace("my-gate", "mine")).collect()
    after = {scene["clip_id"]: scene["candidate"]["after_s"] for scene in done["scenes"]}
    expect([tuple(r) for r in rows] == [
        (clip, clip[:-3], None, traffic[clip], 0.1, outcome, after[clip]) for clip, outcome in (
            ("braking-02", "collision"), ("standing-03", "collision"), ("crossing-04", "collision"), ("bend-05", "off-road"))], f"{rows}")


@pytest.fixture
def dashboard(lakehouse):
    """dashboard(name): the rows of one of its datasets (superset/build_eval_import.py), from the tables of this test."""
    import runpy

    of = runpy.run_path(str(LAKEHOUSE / "superset/build_eval_import.py"))["DATASETS"]
    kinds = {"string": "VARCHAR", "double": "DOUBLE", "bigint": "BIGINT", "boolean": "BOOLEAN"}

    def ask(name):
        found = lakehouse.spark.sql(of[name]["sql"].replace("iceberg.eval.", lakehouse.namespace + "."))
        there = {f.name: kinds.get(f.dataType.simpleString(), f.dataType) for f in found.schema}
        declared = {column: what["type"] for column, what in of[name]["columns"].items()}
        expect(there == declared and found.columns == list(declared), f"{name}: the query returns {there}")
        return [r.asDict() for r in found.collect()]
    return ask


DATASETS = ("verdicts", "verdict_classes", "verdict_scenes", "policy_classes", "runs", "comparisons", "comparison_classes")


def test_the_dashboard_has_its_tables_before_anything_has_run(lakehouse, dashboard):
    os.makedirs(lakehouse.runs)
    lakehouse.land()
    expect([dashboard(name) for name in DATASETS] == [[]] * len(DATASETS), "rows from nowhere")


def test_the_dashboard_leads_from_a_verdict_to_its_scenes(lakehouse, dashboard, pretend, tmp_path, monkeypatch):  # noqa: F811
    """With a verdict about an earlier version, a gate that is not decided yet, and a policy that has run twice."""
    import yaml

    import classes
    import gate
    import registered
    import run_suite
    import suites
    from synthetic import SyntheticAdapter

    from .test_gate import TERMS

    pretend()
    clips = [f"{kind}-{k:02}" for kind in ("bend", "lead", "standing") for k in range(1, 5)]
    release = _release(dict.fromkeys(clips))
    for k, clip in enumerate(release["clips"]):
        clip["traffic"] = 0.4 + 0.05 * k
    monkeypatch.setattr(classes, "conditions", lambda adapter, clips: {clip: "night" if clip == "lead-03" else "day" for clip in clips})
    driven = suites.build(SyntheticAdapter(), "driven", "closed_loop_tracks", "all", release=release)
    terms = {**TERMS, "suite": suites.save(driven, str(tmp_path)), "baseline": "replay_human", "candidate": "constant_velocity", "measure": "failed",
             "screen": None}
    for name in ("mine", "later"):
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump({**terms, "name": name}))
    done = gate.decide(gate.load(str(tmp_path / "mine.yaml")), runs=lakehouse.runs, say=lambda text: None)
    registered.register(gate.load(str(tmp_path / "later.yaml")), os.path.join(lakehouse.runs, "gates", "later"), "gate")
    path = os.path.join(done["folder"], "verdict.json")
    with open(path) as fh:
        verdict = json.load(fh)
    before = {**verdict, "finished_at": "2026-01-01T00:00:00Z", "tried": "another run", "verdict": "fail", "scenes": verdict["scenes"][:3]}
    with open(path, "w") as fh:
        json.dump({**verdict, "earlier": [before]}, fh)
    with monkeypatch.context() as m:
        m.setattr(run_suite.provenance, "now", lambda: "2027-01-01T00:00:00Z")
        m.setattr(run_suite, "_alpasim_version", lambda python: "a newer one")
        twice = run_suite.run(driven, "replay_human", runs=lakehouse.runs)
    lakehouse.land()

    verdicts, earlier, result = {r["verdict_of"]: r for r in dashboard("verdicts")}, "mine (2026-01-01T00:00:00Z)", done["result"]
    expect({k: r["verdict"] for k, r in verdicts.items()} == {"mine": done["verdict"], earlier: "fail", "later": "open"}, f"{verdicts}")
    row = verdicts["mine"]
    expect((row["suite"], row["release"], row["measure"], row["margin"], row["drives"], row["why"])
           == (f"driven {driven['sha256'][:8]}", "2027-01", "share of failed cases", 10.0, 12, done["why"]), f"{row}")
    expect(row["worse_by"] == 100 * result["worse_by"] and row["worse_between"] == " to ".join(f"{100 * end:.1f}" for end in result["interval"]), f"{row}")
    expect((verdicts["later"]["worse_between"], verdicts["later"]["suite"]) == (None, row["suite"]), f"{verdicts['later']}")

    scenes = dashboard("verdict_scenes")
    names = {aspect: name for aspect, (name, _) in classes.ASPECTS.items()}
    parts = [r for r in dashboard("verdict_classes") if r["verdict_of"] == "mine"]
    expect([(r["class_name"], r["says"], r["drives"]) for r in sorted(parts, key=lambda r: r["place"])] == [
        ("all" if part["aspect"] == "all" else f"{names[part['aspect']]}: {part['class']}", part["says"], part["drives"]) for part in done["classes"]],
        f"{parts}")
    expect({r["class_name"].split(":")[0] for r in parts} == {"all", "situation", "light", "traffic", "perception"}, f"test setup: {parts}")
    for part in parts:
        behind = [s for s in scenes if (s["verdict_of"], s["class_name"]) == ("mine", part["class_name"])]
        expect(len(behind) == part["cases"] and len({s["drive_id"] for s in behind}) == part["drives"], f"{part['class_name']}: {len(behind)} scenes")
        expect(sum(s["worse_by"] for s in behind) / len(behind) == pytest.approx(part["worse_by"]), f"{part}")
    expect(len({s["episode_id"] for s in scenes if s["verdict_of"] == earlier}) == 3, "the scenes of another verdict")
    fails = {scene["episode_id"]: {"candidate": "only the candidate", "baseline": "only the baseline"}.get(scene["fails"], scene["fails"]) for scene in done["scenes"]}
    expect({s["episode_id"]: s["fails"] for s in scenes if s["verdict_of"] == "mine"} == fails and "only the candidate" in fails.values(), f"{fails}")

    runs, newest = dashboard("runs"), dashboard("policy_classes")
    expect(len(runs) == 3 and {r["run_id"] for r in newest} == {done["runs"]["candidate"], twice["run_id"]},
           f"not the newest run of each policy: {newest}")
    for r in newest:
        if r["class_name"] == "situation: lead":
            expect((r["class_and_drives"], r["few"], r["drives"]) == ("situation: lead (4 drives, too few)", True, 4), f"{r}")
    expect({r["class_and_drives"] for r in newest if r["drives"] == 1} == {"light: night (1 drive, too few)"}, f"{newest}")


def test_comparisons_of_two_suites_are_landed_and_shown(lakehouse, evaluation, dashboard, stopped_before, monkeypatch, tmp_path):
    """One with two versions of its policy, one that was stopped, one without a verdict, and a gate beside them."""
    import yaml

    import classes
    import compare_suites
    import gate
    import registered
    import run_suite
    import suites
    from nvidia_ingestion import land_runs

    from .test_compare_suites import HARDER, TERMS, _Compared
    from .test_gate import TERMS as OF_A_GATE

    def terms(name, **changes):
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump({**TERMS, "name": name, **changes}))
        return compare_suites.load(str(tmp_path / f"{name}.yaml"))

    def decide(terms, *what, version=1, **how):
        runs = _Compared(tmp_path / "runs", *what, **how)
        monkeypatch.setattr(run_suite, "run", lambda suite, policy, **more: {**runs(suite, policy, **more), "run_id": f"{suite['name']}--{policy}--{version}"})
        monkeypatch.setattr(run_suite.provenance, "now", lambda: f"2027-01-0{version}T00:00:00Z")
        return compare_suites.decide(terms, runs=lakehouse.runs, say=lambda text: None)

    files = {who: suites.save(suites.load(TERMS[who]), str(tmp_path)) for who in ("suite", "control")}
    mine, later = terms("mine", **files), terms("later", policy="route_idm", measure="score", margin=0.05, **files)
    first, second = decide(mine, HARDER), decide(mine, {("constant_velocity", "synthetic-quiet"): 0.4}, version=2)
    registered.register(later, os.path.join(lakehouse.runs, "comparisons", "later"), "comparison")
    other = terms("other")
    registered.register(other, os.path.join(lakehouse.runs, "comparisons", "other"), "comparison")
    stopped = decide(other, {("replay_human", "synthetic-busy"): 0.5})
    (tmp_path / "gate.yaml").write_text(yaml.safe_dump({**OF_A_GATE, "name": "gate"}))
    registered.register(gate.load(str(tmp_path / "gate.yaml")), os.path.join(lakehouse.runs, "gates", "gate"), "gate")
    stopped_before("comparison")
    expect(len(lakehouse.rows("comparison_class")) == 8 and not lakehouse.spark.catalog.tableExists(f"{lakehouse.namespace}.comparison"),
           "a verdict is there before its classes")
    lakehouse.land()

    rows = {(r["comparison"], r["suite_run"]): r for r in lakehouse.rows("comparison")}
    expect({key: (r["verdict"], r["latest"]) for key, r in rows.items()} == {
        ("mine", "synthetic-busy--constant_velocity--1"): ("harder", False), ("mine", "synthetic-busy--constant_velocity--2"): ("not harder", True),
        ("later", None): (None, True), ("other", None): ("stopped", True)}, f"{rows}")
    for done in (first, second):
        row, result = rows["mine", done["runs"]["suite"]], done["result"]
        expect(all(row[k] == result[k] for k in ("measure", "margin", "harder_by", "drives", "cases", "control_drives", "control_cases")), f"{row} {result}")
        expect([row[k] for k in ("low", "high", "suite_value", "control_value")] == [*result["interval"], result["suite"], result["control"]], f"{row}")
        expect((row["suite"], row["control"]) == ("synthetic-busy", "synthetic-quiet") and mine["suite"].endswith(".json"), f"a file and not its name: {row}")
        expect(all(row[k] == done[k] for k in ("policy", "suite", "control", "suite_sha256", "control_sha256", "seeds", "why", "finished_at", "registered_at"))
               and row["terms_sha256"] == done["sha256"] and row["control_run"] == done["runs"]["control"], f"{row}")
        kept = json.loads(row["record"])
        expect(kept["runs"] == done["runs"] and not {"classes", "scenes", "earlier"} & set(kept) and json.loads(row["terms"]) == mine, f"{kept}")
    expect(rows["other", None]["why"] == stopped["why"] and rows["other", None]["drives"] is None and rows["later", None]["measure"] == "score", f"{rows}")
    parts = {(r["suite_run"], r["class"]): r for r in lakehouse.rows("comparison_class")}
    expect(len(parts) == 8 and {r["comparison"] for r in parts.values()} == {"mine"}, f"{len(parts)}")
    for done in (first, second):
        for part in done["classes"]:
            row = parts[done["runs"]["suite"], part["class"]]
            expect([row[k] for k in ("aspect", "says", "position", "drives", "cases", "harder_by", "suite_value", "control_value", "low", "high", "latest", "margin")] == [
                *(part[k] for k in ("aspect", "says", "position", "drives", "cases", "harder_by", "suite", "control")), *part["interval"], done is second, 0.15], f"{row} {part}")
    expect([r["gate"] for r in lakehouse.rows("gate")] == ["gate"], "the gate beside them")
    commits = {table: lakehouse.commits(table) for table in ("gate", "comparison", "comparison_class")}
    lakehouse.land()
    expect({table: lakehouse.commits(table) for table in commits} == commits, "the same verdicts are landed each time")

    # A suite that was given as a file has its name from the runs on it, once they are landed
    known = [land_runs.suite_rows(suites.load(TERMS[who]))[0] for who in ("suite", "control")]
    land_runs.land(lakehouse.spark, f"{lakehouse.namespace}.suite", land_runs.frame(lakehouse.spark, known, land_runs.SUITE), "suite_sha256")
    shown, earlier = {r["comparison_of"]: r for r in dashboard("comparisons")}, "mine (2027-01-01T00:00:00Z)"
    expect({name: r["verdict"] for name, r in shown.items()} == {"mine": "not harder", earlier: "harder", "other": "stopped", "later": "open"}, f"{shown}")
    row, called = shown[earlier], tuple(f"{name} {suites.load(name)['sha256'][:8]}" for name in ("synthetic-busy", "synthetic-quiet"))
    expect((row["suite"], row["control"], row["measure"], row["margin"], row["suite_value"], row["control_value"], row["drives"], row["control_drives"]) == (
        *called, "share of failed cases", 15.0, 100.0, 60.0, 30, 30), f"{row}")
    expect((shown["later"]["suite"], shown["later"]["control"]) == called and later["control"].endswith(".json"), f"{shown['later']}")
    expect(row["harder_by"] == pytest.approx(40.0) and row["harder_between"] == "16.6 to 59.3" and shown["later"]["harder_between"] is None, f"{row}")
    names = {aspect: name for aspect, (name, _) in classes.ASPECTS.items()}
    found = [r for r in dashboard("comparison_classes") if r["comparison_of"] == earlier]
    expect([(r["class_name"], r["says"], r["drives"], r["harder_by"]) for r in sorted(found, key=lambda r: r["place"])] == [
        ("all" if part["aspect"] == "all" else f"{names[part['aspect']]}: {part['class']}", part["says"], part["drives"], pytest.approx(100 * part["harder_by"]))
        for part in first["classes"]], f"{found}")
