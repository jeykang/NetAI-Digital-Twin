"""The data behind the evaluation: episode tables, rollouts, features, published runs and the
files that go to the cluster and to the simulators."""
import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
import types
from pathlib import Path
from unittest import mock

import pytest

from .contracts import LAKEHOUSE, expect


# ── recording condition of an episode ────────────────────────────────────────────────────

WINTER, FILMED, GONE = "winter-evening", "bright-by-its-footage", "not-in-the-metadata"
REMOVED = "b7546427-a80c-4982-889a-a1c73d7a10cc"        # on nvidia_ingestion/withdrawn_clips.csv
# What the current rule makes of them: the sun has set at 17 h in a German December, the
# footage of a clip labelled 2 h is bright, and nothing is known about the third.
CURRENT = {WINTER: "night", FILMED: "day", GONE: "unknown"}


@pytest.fixture
def episode_files(tmp_path):
    """user_data/ with an old and a new episode file, and the dataset they are about. The old
    file is the first by name and the last by its time on disk (it was copied here later)."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    root, user_data = tmp_path / "dataset", tmp_path / "user_data"
    for folder in (root / "metadata", root / ".sky", user_data):
        folder.mkdir(parents=True)
    pq.write_table(pa.table({"clip_id": [WINTER, FILMED], "hour_of_day": [17, 2], "month": [12, 11],
                             "country": ["Germany", "France"]}), root / "metadata/data_collection.parquet")
    pq.write_table(pa.table({"clip_id": [FILMED, GONE], "sky_value": [180.0, 180.0]}),
                   root / ".sky/sky_brightness.parquet")

    def write(name, created_at, mode_column, episodes):
        path = user_data / name
        pq.write_table(pa.Table.from_pylist([{
            "episode_id": episode, "clip_id": clip, "kind": "decision_window", "augmentation": "none",
            mode_column: "openloop-mfpdms", "n_actors": actors, "condition": condition,
            "scenario_id": f"{condition}|none|openloop-mfpdms", "created_at": created_at}
            for episode, clip, actors, condition in episodes]), path)
        return path

    # The bands of the hour that were in use before: 17 h is day and 2 h is night.
    old = write("episodes_nurec_slice.parquet", "2026-10-06T09:00:00", "validator_mode", [
        ("winter-a", WINTER, 1, "day"), ("winter-b", WINTER, 1, "day"),
        ("filmed-a", FILMED, 1, "night"), ("gone-a", GONE, 1, "day"),
        ("removed-a", REMOVED, 1, "day")])          # from before the clip was withdrawn
    write("episodes_ondisk.parquet", "2026-12-20T09:00:00", "serving_mode", [
        ("winter-a", WINTER, 2, "night"), ("winter-c", WINTER, 2, "night"),
        ("filmed-b", FILMED, 2, "night")])
    os.utime(old)
    return types.SimpleNamespace(root=root, user_data=user_data)


def build_episode_tables(iceberg, monkeypatch, files):
    from nvidia_ingestion import build_episode_tables as job

    spark, cfg = iceberg
    monkeypatch.setenv("SPARK_CATALOG_NAME", cfg.spark_catalog_name)
    monkeypatch.setenv("NVIDIA_NS_GOLD", cfg.nvidia.namespace_gold)
    monkeypatch.setenv("NVIDIA_SOURCE_PATH", str(files.root))
    monkeypatch.setattr(job, "build_spark_session", lambda *args, **kwargs: spark)
    monkeypatch.setattr(type(spark), "stop", lambda self: None)
    monkeypatch.setattr(sys, "argv", ["build_episode_tables.py", "--inputs",
                                      str(files.user_data / "episodes_*.parquet")])
    with monkeypatch.context() as container:    # the Python that spark-submit starts has no pyarrow
        for name in ("pyarrow", "pyarrow.parquet"):
            container.setitem(sys.modules, name, None)
        job.main()
    gold = f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}"
    return ({r.episode_id: r for r in spark.table(gold + ".episode").collect()},
            {r.scenario_id: r for r in spark.table(gold + ".scenario").collect()})


def test_episode_table_has_the_current_condition_of_every_clip(iceberg, monkeypatch, episode_files):
    episodes, scenarios = build_episode_tables(iceberg, monkeypatch, episode_files)
    expect(sorted(episodes) == ["filmed-a", "filmed-b", "gone-a", "winter-a", "winter-b", "winter-c"],
           f"episodes {sorted(episodes)}")
    for name, row in episodes.items():
        expect(row.condition == CURRENT[row.clip_id],
               f"{name} of {row.clip_id} is {row.condition}, the rule says {CURRENT[row.clip_id]}")
        expect(row.scenario_id == f"{row.condition}|none|openloop-mfpdms",
               f"{name} is {row.condition} and in the class {row.scenario_id}")
    expect(episodes["winter-a"].n_actors == 2, "the row of the older file was kept")
    counts = {name: (row.n_episodes, row.n_clips) for name, row in scenarios.items()}
    expect(counts == {"night|none|openloop-mfpdms": (3, 1), "day|none|openloop-mfpdms": (2, 1),
                      "unknown|none|openloop-mfpdms": (1, 1)}, f"scenario classes {counts}")


def test_episode_table_without_the_dataset_follows_the_newest_file(
    iceberg, monkeypatch, episode_files, capsys
):
    shutil.rmtree(episode_files.root)               # a container that has /user_data only
    episodes, _ = build_episode_tables(iceberg, monkeypatch, episode_files)
    labels = {name: row.condition for name, row in episodes.items()}
    expect(labels == {"winter-a": "night", "winter-b": "night", "winter-c": "night",
                      "filmed-a": "night", "filmed-b": "night", "gone-a": "day"}, f"labels {labels}")
    out = capsys.readouterr().out
    expect("cannot be read" in out and "newest file" in out, f"the job does not say so: {out}")


def test_figure_counts_what_the_episode_table_holds(tmp_path, monkeypatch, episode_files):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    pytest.importorskip("pandas")
    pq.write_table(pa.table({"clip_id": [WINTER], "serving_mode": ["closedloop-nurec"]}),
                   episode_files.user_data / "rollouts.parquet")
    # matplotlib is not needed to count: everything the script draws with is a stand-in.
    plot = mock.MagicMock()
    plot.pyplot.subplots.return_value = (mock.MagicMock(), mock.MagicMock())
    plot.colors.to_rgb.return_value = (0.1, 0.1, 0.1)
    plot.colors.LinearSegmentedColormap.from_list.return_value = lambda value: (0.5, 0.5, 0.5, 1.0)
    for name in ("", ".pyplot", ".colors"):
        monkeypatch.setitem(sys.modules, "matplotlib" + name,
                            plot if not name else getattr(plot, name[1:]))
    monkeypatch.setenv("NVIDIA_SOURCE_PATH", str(episode_files.root))
    script = tmp_path / "evaluation/fig_scenario_space.py"
    script.parent.mkdir()
    shutil.copy(LAKEHOUSE / "evaluation/fig_scenario_space.py", script)
    monkeypatch.setattr(sys, "path", list(sys.path))
    drawn = runpy.run_path(str(script))
    labels = dict(zip(drawn["ep"]["episode_id"], drawn["ep"]["condition"]))
    clips = dict(zip(drawn["ep"]["episode_id"], drawn["ep"]["clip_id"]))
    expect(labels == {name: CURRENT[clip] for name, clip in clips.items()}, f"labels {labels}")
    expect("removed-a" not in labels, "episodes of a withdrawn clip are counted")
    expect(list(drawn["ro"]["condition"]) == ["night"], "the rollout has another condition")
    kept = drawn["ep"].set_index("episode_id")["n_actors"]
    expect(kept["winter-a"] == 2, "the row of the older file was kept")


def test_episode_generator_labels_by_the_same_rule_and_lists_any_root(
    tmp_path, evaluation, monkeypatch, episode_files, capsys
):
    pq = pytest.importorskip("pyarrow.parquet")
    import adapters
    import episodes

    # A slice of the dataset lies elsewhere and has no list of its clips.
    folder = tmp_path / "slice/labels/egomotion/egomotion.chunk_0001"
    folder.mkdir(parents=True)
    for clip in CURRENT:
        (folder / f"{clip}.egomotion.parquet").write_bytes(b"")
    monkeypatch.setattr(adapters.NvidiaAdapter, "_CLIP_CACHE", str(tmp_path / "clip_list.json"))
    monkeypatch.setattr(episodes, "decision_windows", lambda root, clips, workers: [
        {"episode_id": clip, "clip_id": clip, "augmentation": "none", "serving_mode": "openloop-mfpdms"}
        for clip in clips])
    monkeypatch.setattr(episodes, "META", str(episode_files.root / "metadata/data_collection.parquet"))
    monkeypatch.setattr(episodes, "SKY", str(episode_files.root / ".sky/sky_brightness.parquet"))

    def generate():
        out = tmp_path / "episodes.parquet"
        monkeypatch.setattr(sys, "argv", [
            "episodes.py", "--root", str(tmp_path / "slice"), "--no-aug", "--no-nurec", "--no-twins",
            "--out", str(out), "--scenarios-out", str(tmp_path / "scenarios.parquet")])
        try:
            episodes.main()
        except SystemExit as stop:
            expect(False, f"stopped: {stop}")
        return {r["clip_id"]: (r["condition"], r["scenario_id"]) for r in pq.read_table(out).to_pylist()}

    expect(generate() == {clip: (label, f"{label}|none|openloop-mfpdms") for clip, label in CURRENT.items()},
           "the generator labels a clip differently from the table")
    shutil.rmtree(episode_files.root)
    labels = {label for label, _ in generate().values()}
    out = capsys.readouterr().out
    expect(labels == {"unknown"} and "WARNING" in out, f"no warning about the labels {labels}: {out}")


# ── open-loop scores against closed-loop outcomes ────────────────────────────────────────

TARGET = "offroad_or_collision_at_fault"


def test_an_outcome_comes_from_the_first_rollout_that_has_one(tmp_path, evaluation):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    import skip

    pd.DataFrame({                                  # rollout 0 of A broke off before it was scored
        "clip_id": ["A", "A", "A", "B", "C", "C"], "rollout_id": ["0", "1", "2", "0", "0", "1"],
        TARGET: [None, 1.0, 0.0, 0.0, None, None], "progress": [0.1, 0.4, 0.9, 0.8, None, None],
    }).to_parquet(tmp_path / "per_clip.parquet", index=False)
    df = skip.build_features(str(tmp_path / "no-axes"), [], [("vavam", str(tmp_path / "per_clip.parquet"))], None)
    rows = {r["clip_id"]: r for r in df.to_dict("records")}
    outcomes = {clip: row[f"cl_vavam_{TARGET}"] for clip, row in rows.items()}
    expect(outcomes["A"] == 1.0, f"clip A has the outcome 1 in rollout 1, the table says {outcomes['A']}")
    expect(outcomes["B"] == 0.0 and pd.isna(outcomes["C"]), f"outcomes {outcomes}")
    expect(rows["A"]["cl_vavam_progress"] == 0.1, "a value that rollout 0 does have was replaced")
    expect([rows[c]["cl_vavam_n_rollouts"] for c in "ABC"] == [3, 1, 2], "rollouts miscounted")


def test_correlation_counts_clips_not_rollouts(tmp_path, evaluation, monkeypatch, capsys):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    pytest.importorskip("scipy")
    import correlate_alpasim

    clips = [f"clip{i}" for i in range(5)]
    open_loop = pd.DataFrame({"clip_id": clips, "policy": ["vavam"] * 5,
                              "mf_pdms": [0.1, 0.5, 0.3, 0.9, 0.7]})
    open_loop.to_parquet(tmp_path / "open.parquet", index=False)
    pd.DataFrame([{"clip_id": c, "rollout_id": str(k), "progress": i / 10 + k / 100,
                   "offroad": None if k == 0 else float(k == 1)}
                  for i, c in enumerate(clips) for k in range(4)]).to_parquet(tmp_path / "closed.parquet")

    def correlate():
        monkeypatch.setattr(sys, "argv", ["correlate_alpasim.py", "--mfpdms", str(tmp_path / "open.parquet"),
                                          "--alpasim", str(tmp_path / "closed.parquet"),
                                          "--out", str(tmp_path / "out.parquet")])
        correlate_alpasim.main()
        return pd.read_parquet(tmp_path / "out.parquet").set_index("alpasim_metric"), capsys.readouterr().out

    result, out = correlate()
    expect(result.loc["progress", "n"] == 5, f"n = {result.loc['progress', 'n']} for five clips")
    joined = pd.read_parquet(tmp_path / "out.joined.parquet").set_index("clip_id")
    expect(joined.loc["clip2", "progress"] == pytest.approx(0.215), "not the mean over the rollouts")
    expect(joined.loc["clip2", "offroad"] == pytest.approx(1 / 3), "a rollout without a value was counted")
    expect("WARNING" not in out, out)

    open_loop.assign(evaluator_version=[None, 2, 2, 2, 2]).to_parquet(tmp_path / "open.parquet", index=False)
    expect("versions [1, 2]" in correlate()[1], "scores of two versions were mixed without a word")


def test_feature_table_warns_about_scores_of_different_versions(tmp_path, evaluation, capsys):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    import skip

    files = {}
    for policy, version in (("old", None), ("new", 2), ("newer", 2)):
        rows = pd.DataFrame({"clip_id": ["A", "B"], "policy": [policy] * 2, "mf_pdms": [0.9, 0.4],
                             "t0_us": [1, 1]})
        files[policy] = str(tmp_path / f"{policy}.parquet")
        (rows if version is None else rows.assign(evaluator_version=version)).to_parquet(files[policy])

    def features(open_loop, per_decision=()):
        skip.build_features(str(tmp_path / "no-axes"), [files[p] for p in open_loop], [], None,
                            [files[p] for p in per_decision])
        return capsys.readouterr().out

    expect("WARNING" not in features(["new", "newer"]) + features(["old"]), "warned about one version")
    for out in (features(["old", "new"]), features(["new"], ["old"])):
        expect("WARNING" in out and "old.parquet: version 1" in out and "new.parquet: version 2" in out, out)


# ── results published in Iceberg ─────────────────────────────────────────────────────────

@pytest.fixture
def published(tmp_path, iceberg, evaluation, monkeypatch):
    """A local table, and `publish`: puts a results file in it with publish.py and returns the
    values of a column by (run_id, policy, clip_id), a list for each."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import publish

    spark, config = iceberg
    for key, value in (("", "org.apache.iceberg.spark.SparkCatalog"), (".type", "hadoop"),
                       (".warehouse", spark.conf.get("spark.sql.catalog.audit.warehouse"))):
        spark.conf.set("spark.sql.catalog.iceberg" + key, value)
    monkeypatch.setattr(publish, "build_spark", lambda: spark)
    monkeypatch.setattr(spark, "stop", lambda: None)            # the other tests need it
    table = f"{config.nvidia.namespace_gold}.policy_runs"

    def run(run_id, policy, scores, show="mf_pdms", **columns):
        pq.write_table(pa.Table.from_pylist([
            {"clip_id": clip, "policy": policy, "mf_pdms": score, "decision_ids": [clip + ":decision:1"],
             **columns} for clip, score in scores.items()]), tmp_path / "results.parquet")
        monkeypatch.setattr(sys, "argv", ["publish.py", str(tmp_path / "results.parquet"),
                                          "--namespace", config.nvidia.namespace_gold,
                                          *(["--run-id", run_id] if run_id else [])])
        publish.main()
        rows = {}
        for row in spark.table(f"iceberg.{table}").collect():
            rows.setdefault((row.run_id, row.policy, row.clip_id), []).append(row[show])
        return rows

    return types.SimpleNamespace(spark=spark, table=table, publish=run)


def test_publishing_a_run_again_replaces_its_rows(published, capsys):
    published.publish("nightly", "constant_velocity", {"a": 0.5, "b": 0.7, "c": 0.9})
    published.publish("nightly", "reactive_idm", {"a": 0.6})
    published.publish("owner's run", "constant_velocity", {"a": 0.4, "b": 0.3})
    # Table maintenance puts the rows of several runs into one file.
    published.spark.sql(f"CALL iceberg.system.rewrite_data_files(table => '{published.table}', "
                        "options => map('rewrite-all', 'true'))")
    commits = published.spark.table(f"iceberg.{published.table}.snapshots").count
    before = commits()
    expect("replaced" not in capsys.readouterr().out, "a first publication replaces nothing")

    rows = published.publish("nightly", "constant_velocity", {"a": 0.55, "b": 0.75})
    others = {("nightly", "reactive_idm", "a"): [0.6],
              ("owner's run", "constant_velocity", "a"): [0.4], ("owner's run", "constant_velocity", "b"): [0.3]}
    expect(rows == {("nightly", "constant_velocity", "a"): [0.55],
                    ("nightly", "constant_velocity", "b"): [0.75], **others}, f"the table holds {rows}")
    expect(commits() == before + 1, f"{commits() - before} commits: readers saw the run half replaced")
    expect("3 rows of this run_id and policy" in capsys.readouterr().out, "nothing said about the old rows")


def test_published_table_gets_the_columns_it_lacks(published):
    clip = {"a": 0.5}
    published.publish("old", "constant_velocity", clip, wall_s=1.0)
    rows = published.publish("new", "constant_velocity", clip, "evaluator_version", evaluator_version=2)
    old, new = ("old", "constant_velocity", "a"), ("new", "constant_velocity", "a")
    expect(rows == {old: [None], new: [2]}, f"evaluator_version: {rows}")
    rows = published.publish("old", "constant_velocity", clip, "evaluator_version", wall_s=2.0)
    expect(rows == {old: [None], new: [2]}, f"evaluator_version after a file without it: {rows}")
    rows = published.publish("new", "constant_velocity", clip, "wall_s", evaluator_version=2)
    expect(rows == {old: [2.0], new: [None]}, f"wall_s: {rows}")


def test_published_rows_keep_the_date_and_the_commit_of_their_run(published, capsys):
    clip, key = {"a": 0.5}, ("run", "constant_velocity", "a")
    made = {"evaluated_at": "2026-12-01T10:00:00Z", "code_sha": "0123abc"}
    rows = published.publish("run", "constant_velocity", clip, "evaluated_at", **made)
    expect(rows == {key: [made["evaluated_at"]]}, f"evaluated_at: {rows}")
    rows = published.publish("run", "constant_velocity", clip, "code_sha", **made)
    expect(rows == {key: [made["code_sha"]]}, f"code_sha: {rows}")
    expect("those of now" not in capsys.readouterr().out, "says that they are made up")
    rows = published.publish("run", "constant_velocity", clip, "evaluated_at")
    expect(rows[key][0] > made["evaluated_at"] and "those of now" in capsys.readouterr().out, f"{rows}")


def test_a_column_without_any_value_can_be_published(published):
    """Spark cannot tell what type the weights of a policy have that has none."""
    clip = {"a": 0.5}
    published.publish("rules", "constant_velocity", clip, checkpoint_sha256=None)
    rows = published.publish("learned", "vavam", clip, "checkpoint_sha256", checkpoint_sha256="77ff")
    expect(rows == {("rules", "constant_velocity", "a"): [None], ("learned", "vavam", "a"): ["77ff"]}, f"{rows}")
    rows = published.publish("rules", "constant_velocity", clip, "checkpoint_sha256", checkpoint_sha256=None)
    expect(rows[("rules", "constant_velocity", "a")] == [None], f"{rows}")


def test_run_ids_that_begin_alike_do_not_collide(published):
    """Of two jobs that publish at the same time, Iceberg stops the second when the smallest and
    largest run_id it noted for the files of the first could include the second's."""
    ids = [f"nightly-2026-08-11-part{n}" for n in range(3)]
    noted = lambda: {tuple(row) for row in published.spark.sql(
        "SELECT readable_metrics.run_id.lower_bound, readable_metrics.run_id.upper_bound "
        f"FROM iceberg.{published.table}.files").collect()}
    published.publish(ids[0], "constant_velocity", {"a": 0.5})
    expect(noted() == {(ids[0], ids[0])}, f"a new table: {noted()}")
    # a table that an earlier publish.py has created
    published.spark.sql(f"ALTER TABLE iceberg.{published.table} "
                        "UNSET TBLPROPERTIES ('write.metadata.metrics.column.run_id')")
    for n in (1, 2):
        published.publish(ids[n], "constant_velocity", {"a": 0.5})
    expect(noted() == {(i, i) for i in ids}, f"an existing table: {noted()}")


@pytest.mark.parametrize("ahead", ["created the table", "added the column"])
def test_a_job_that_publishes_at_the_same_time_is_no_error(published, monkeypatch, capsys, ahead):
    """Another job has done it between this one's look at the table and its own attempt."""
    spark, clip = published.spark, {"a": 0.5}
    published.publish("theirs", "constant_velocity", clip)
    exists, sql, late = spark.catalog.tableExists, spark.sql, []

    def look(name):
        if ahead == "created the table" and not late:
            late.append(name)
            return False
        return exists(name)

    def change(statement, *args, **kwargs):
        if ahead == "added the column" and "ADD COLUMNS" in statement and not late:
            late.append(statement)
            sql(statement)
        return sql(statement, *args, **kwargs)

    monkeypatch.setattr(spark.catalog, "tableExists", look)
    monkeypatch.setattr(spark, "sql", change)
    rows = published.publish("ours", "constant_velocity", clip, "evaluator_version", evaluator_version=2)
    said = capsys.readouterr().out
    expect(late and "trying once more: " in said and "already exists" in said, f"does not say why: {said}")
    expect(rows == {("theirs", "constant_velocity", "a"): [None], ("ours", "constant_velocity", "a"): [2]}, f"{rows}")


def test_only_a_job_that_was_overtaken_tries_again(published, monkeypatch):
    """Not after Ctrl-C, for one, which PySpark reports as an error of the call it was in."""
    clip = {"a": 0.5}
    published.publish("theirs", "constant_velocity", clip)
    sql = published.spark.sql
    for error, tries in ((RuntimeError("An error occurred while calling o94.sql"), 1), (MemoryError(), 1),
                         (RuntimeError("An error occurred while calling o94.sql.\n: org.apache.iceberg.exceptions."
                                       "CommitFailedException: Table has been changed\n\tat java.base/..."), 2)):
        tried = []

        def broken(statement, *args, **kwargs):
            if "MERGE INTO" in statement:
                tried.append(statement)
                raise error
            return sql(statement, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(published.spark, "sql", broken)
            with pytest.raises(type(error)):
                published.publish("ours", "constant_velocity", clip)
        expect(len(tried) == tries, f"{error!r}: tried {len(tried)} times")


def test_two_jobs_without_a_run_id_do_not_share_one(published, monkeypatch):
    import publish

    monkeypatch.setattr(publish.time, "time", lambda: 1795000000.0)
    published.publish(None, "constant_velocity", {"a": 0.5})
    rows = published.publish(None, "constant_velocity", {"b": 0.6})
    expect(sorted(clip for _, _, clip in rows) == ["a", "b"], f"the second has replaced the first: {rows}")


# ── closed-loop rollouts ─────────────────────────────────────────────────────────────────

TWIN = "ac73935a-548f-402f-8a6b-16688261b219"
BEFORE, AFTER = 1791000000, 1795000000              # around the change of the bridge on 2026-10-07


@pytest.fixture
def simulators(tmp_path, evaluation, monkeypatch):
    """evaluation/rollouts.py on empty run folders, and functions that add a run to them."""
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    import rollouts

    alpasim, hugsim, episodes = tmp_path / "alpasim", tmp_path / "hugsim", []
    (hugsim / "runs").mkdir(parents=True)
    (alpasim / "repo/data/scenes").mkdir(parents=True)
    (alpasim / "repo/data/scenes/sim_scenes.csv").write_text("scene_id,uuid,last_modified\n")
    (tmp_path / "staged" / TWIN).mkdir(parents=True)
    for name, path in (("ALPA", alpasim), ("HUG", hugsim), ("STAGED", tmp_path / "staged"),
                       ("NUREC_OUT", tmp_path / "none"),
                       ("SIM_SCENES", alpasim / "repo/data/scenes/sim_scenes.csv")):
        monkeypatch.setattr(rollouts, name, str(path))

    def summarize(command, **kwargs):               # stands in for the container
        (hugsim / "runs/.rollouts_summary.json").write_text(json.dumps(episodes))

    monkeypatch.setattr(rollouts, "subprocess",
                        types.SimpleNamespace(run=summarize, DEVNULL=subprocess.DEVNULL))

    def drive_alpasim(run, scores, started=AFTER, model_type="harness", policy="constant_velocity", **columns):
        """A run with one rollout per entry of `scores`: (collision, off-road), None for no value."""
        folder = alpasim / "runs" / run
        folder.mkdir(parents=True)
        (folder / "wizard-config.yaml").write_text("local_usdz_dir: null\n")
        os.utime(folder / "wizard-config.yaml", (started, started))
        (folder / "driver-config.yaml").write_text(
            f"model:\n  model_type: {model_type}\n  checkpoint_path: {policy}\n")
        pd.DataFrame([{"clip_id": TWIN, "rollout_id": str(k), "collision_any": hit, "offroad": off,
                       "offroad_or_collision": None if hit is None else max(hit, off or 0.0),
                       "dist_traveled_m": None if hit is None else 40.0 + k, **columns}
                      for k, (hit, off) in enumerate(scores)]).to_parquet(folder / "per_clip.parquet")
        return folder

    def drive_hugsim(run, end="complete"):
        episodes.append({"episode_dir": f"runs/{run}/{TWIN[:8]}_lidar_rec_02", "end": end, "sim_s": 9.0,
                         "dist_m": 80.0, "max_gap_m": 1.0, "offroad_t": None, "offroad_dist_m": None})

    def table():
        out = tmp_path / "rollouts.parquet"
        monkeypatch.setattr(sys, "argv", ["rollouts.py", "--out", str(out)])
        rollouts.main()
        return pd.read_parquet(out)

    return types.SimpleNamespace(alpasim=drive_alpasim, hugsim=drive_hugsim, table=table,
                                 file=tmp_path / "rollouts.parquet")


def test_rollout_without_metrics_has_no_verdict(simulators, capsys):
    pd = pytest.importorskip("pandas")
    simulators.alpasim("run", [(0.0, 0.0), (None, None), (1.0, 0.0), (0.0, 1.0)])
    simulators.hugsim("pai_cvwu_ltf")
    rows = simulators.table()
    verdicts = [(None if pd.isna(o) else o, None if pd.isna(f) else bool(f))
                for o, f in zip(rows["outcome"], rows["failed"])]
    expect(verdicts == [("clean", False), (None, None), ("collision", True), ("off-road", True),
                        ("complete", False)], f"outcome and failed of the rollouts: {verdicts}")
    out = capsys.readouterr().out
    expect("5 rollouts" in out and "1 without a verdict" in out, out)
    expect("0.667" in out, f"the failure rate is not taken over the rollouts with a verdict: {out}")


def test_scene_without_a_map_leaves_the_outcome_open(simulators):
    """AlpaSim cannot tell there whether the car left the road."""
    pd = pytest.importorskip("pandas")
    simulators.alpasim("v3_ours_noscore", [(0.0, None), (1.0, None)])
    rows = simulators.table()
    verdicts = [(None if pd.isna(o) else o, bool(f)) for o, f in zip(rows["outcome"], rows["failed"])]
    expect(verdicts == [(None, False), ("collision", True)], f"outcome and failed: {verdicts}")


def test_a_rollout_names_the_scene_the_seed_and_the_simulator_of_its_run(simulators, evaluation, capsys):
    pd = pytest.importorskip("pandas")
    import rollouts

    with open(rollouts.SIM_SCENES, "a") as catalogue:
        catalogue.write(f"clipgt-{TWIN},newest-today,2026-12-01\n")
    seed = 2**32 - 1                                # the largest one that AlpaSim draws
    simulators.alpasim("a-says-it", [(0.0, 0.0)], scene_uuid="the-one-it-ran", driver_seed=seed,
                       simulator_version="0.3.0", renderer_version="26.02")
    simulators.alpasim("b-older", [(0.0, 0.0)])
    simulators.hugsim("pai_vavam_s2_ltf")
    rows = simulators.table().set_index("run")
    columns = ["episode_id", "scene_uuid", "seed", "simulator_version", "renderer_version"]
    found = {run: [None if pd.isna(v) else v for v in rows.loc[run, columns]] for run in ("a-says-it", "b-older")}
    expect(found == {"a-says-it": [f"{TWIN}:nurec:the-one-it-ran", "the-one-it-ran", seed, "0.3.0", "26.02"],
                     "b-older": [f"{TWIN}:nurec:newest-today", None, None, None, None]}, f"{found}")
    expect("1 AlpaSim rollouts do not say which scene file they ran" in capsys.readouterr().out, "the guess is silent")


def test_hugsim_run_of_any_name_is_read(simulators):
    for run in ("pai_ltf", "pai_cv_ltf", "pai_wu_ltf", "pai_vavam_front100wu_s2_ltf"):
        simulators.hugsim(run)
    rows = simulators.table()
    found = [(r.run, r.policy, r.warmup_s) for r in rows.itertuples()]
    expect(found == [("pai", "ltf", 0.0), ("pai_cv", "constant_velocity", 0.0), ("pai_wu", "ltf", 3.0),
                     ("pai_vavam_front100wu_s2", "vavam", 3.0)], f"runs read as {found}")


def test_rollouts_say_which_bridge_drove_them(simulators, capsys):
    line = "[driver] INFO policy bridge version 3, wrapping constant_velocity\n"
    simulators.alpasim("a-first", [(0.0, 0.0)], started=BEFORE)
    between = simulators.alpasim("b-between", [(0.0, 0.0)])
    between.with_name("b-between.log").write_text("bridge: AlpaSim reported zero speed\n")
    console = simulators.alpasim("c-console", [(0.0, 0.0)])
    console.with_name("c-console.log").write_text("starting\n" + line)
    for run, log in (("d-own-file", "driver/policy-bridge.log"), ("e-slurm", "txt-logs/driver-0.txt")):
        path = simulators.alpasim(run, [(0.0, 0.0)]) / log
        path.parent.mkdir()
        path.write_text(line)
    simulators.alpasim("f-own-driver", [(0.0, 0.0)], model_type="vam")
    older = simulators.alpasim("g-older", [(0.0, 0.0)])
    older.with_name("g-older.log").write_text(line.replace("version 3", "version 2"))
    rows = simulators.table().set_index("run")
    found = {run: rows.loc[run, "bridge"] for run in rows.index}
    expect(found == {"a-first": "zero-speed bug", "b-between": "poses not read", "c-console": "fixed",
                     "d-own-file": "fixed", "e-slurm": "fixed", "f-own-driver": None,
                     "g-older": "version 2"}, f"bridges {found}")
    out = capsys.readouterr().out
    expect("1 (zero-speed bug)" in out and "1 (poses not read)" in out, out)


def test_comparison_uses_verdicts_of_the_current_bridge(simulators, evaluation, tmp_path, monkeypatch, capsys):
    pytest.importorskip("pandas")
    import compare_simulators

    simulators.alpasim("between", [(1.0, 0.0), (1.0, 0.0)])         # an older bridge: always hits something
    run = simulators.alpasim("current", [(0.0, 0.0), (None, None)])
    run.with_name("current.log").write_text("policy bridge version 3, wrapping constant_velocity\n")
    simulators.hugsim("pai_cvwu_ltf", end="collision")
    simulators.table()
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["compare_simulators.py", "--policy", "constant_velocity", "--rollouts",
                                      str(simulators.file), "--out", str(tmp_path / "comparison.csv")])
    compare_simulators.main()
    out = capsys.readouterr().out
    expect("| ac73935a | 0/1 failed (1 without a verdict), 40.0 m | — | 1/1 failed, 80.0 m | — | no |" in out, out)
    expect("2 (poses not read)" in out, f"the rollouts left out are not named: {out}")


# ── clips converted for reconstruction ───────────────────────────────────────────────────

# Stand-ins for ncore/stage_pai_clip.py and NVIDIA's converter, which need the network and a GPU.
# They use their folders as the originals do: the staged clip is made of links to the dataset, and
# the converter works in its own repository and returns 0 for a clip that it does not find.
STAGE = """
import os, sys
root, clip, out = sys.argv[2::2]
if not os.path.exists(f"{root}/{clip}.mp4"):
    sys.exit(f"{clip}: nothing under {root}")
os.makedirs(f"{out}/{clip}", exist_ok=True)
if clip != "overlooked":
    os.symlink(f"{root}/{clip}.mp4", f"{out}/{clip}/camera.mp4")
"""
CONVERT = """
import os, sys
_, _, staged, _, out, _, _, clip = sys.argv
if "camera.mp4" not in os.listdir(f"{staged}/{clip}"):
    print("WARNING: clip not found")
elif open(f"{staged}/{clip}/camera.mp4").read() == "damaged":
    sys.exit("cannot decode the video")
else:
    os.makedirs(f"{out}/pai_{clip}")
    open(f"{out}/pai_{clip}/pai_{clip}.json", "w").write("{}")
"""


@pytest.fixture
def ncore_mode(tmp_path, evaluation, monkeypatch):
    """`materialize.py ncore` for the clips named, started in the folder above its paths. Returns
    what it exits with (None for success) and the manifest it leaves."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import materialize

    converter = tmp_path / "ncore/repo/tools/data_converter/pai/converter.py"
    converter.parent.mkdir(parents=True)
    converter.write_text(CONVERT)
    (tmp_path / "ncore/stage_pai_clip.py").write_text(STAGE)
    work = tmp_path / "work"
    (work / "dataset").mkdir(parents=True)
    for clip in ("good", "better", "damaged", "overlooked"):
        (work / f"dataset/{clip}.mp4").write_text(clip)
    for name, value in (("NCORE_DIR", tmp_path / "ncore"), ("NCORE_REPO", tmp_path / "ncore/repo"),
                        ("NCORE_PY", sys.executable)):
        monkeypatch.setattr(materialize, name, str(value))
    monkeypatch.chdir(work)

    def run(clips, budget):
        (work / "clips.txt").write_text("\n".join(clips))
        pq.write_table(pa.table({"clip_id": clips, "p_fail": [0.5] * len(clips)}), work / "triage.parquet")
        monkeypatch.setattr(sys, "argv", ["materialize.py", "ncore", "--clips-file", "clips.txt", "--root", "dataset",
                                          "--out", "served", "--triage", "triage.parquet", "--budget", budget])
        code = None
        try:
            materialize.main()
        except SystemExit as stop:
            code = stop.code
        return code, json.loads((work / "served/manifest.json").read_text())

    return run


def test_clips_are_converted_from_and_to_relative_paths(ncore_mode):
    code, manifest = ncore_mode(["good", "better", "damaged"], "1.0")
    stores = {row["clip_id"]: Path(row["ncore"]) for row in manifest["served"]}
    expect(list(stores) == ["good", "better"], f"converted {list(stores)}, failed: {manifest['failed']}")
    expect(all((store / f"pai_{clip}.json").is_file() and store.is_absolute() for clip, store in stores.items()),
           f"the manifest names {stores}")
    expect(code is None and [row["clip_id"] for row in manifest["failed"]] == ["damaged"],
           f"exit {code}, failed: {manifest['failed']}")


@pytest.mark.parametrize("clips", [["damaged"], ["not-on-disk"], ["overlooked"], ["damaged", "overlooked"]], ids=str)
def test_conversion_without_a_result_is_a_failure(ncore_mode, clips):
    code, manifest = ncore_mode(clips, "1.0")
    expect(not manifest["served"] and [row["clip_id"] for row in manifest["failed"]] == clips, f"{manifest}")
    expect(code, "nothing was converted, and the program reports success")
    expect(manifest["triage"]["kept_by_screen"] == clips, "the manifest lacks the triage")


def test_an_empty_selection_is_no_failed_conversion(ncore_mode):
    code, manifest = ncore_mode(["good"], "0")
    expect(code is None and not manifest["served"] + manifest["failed"], f"exit {code}: {manifest}")


@pytest.mark.parametrize("mode", ["openloop", "nurec"])
def test_withdrawn_clips_are_not_served(tmp_path, evaluation, monkeypatch, capsys, mode):
    pytest.importorskip("pyarrow")
    import materialize

    clips = [KEPT, REMOVED, OTHER, UNLISTED]
    audited(tmp_path)
    (tmp_path / "clips.txt").write_text("\n".join(clips) + "\n")
    (tmp_path / "cache").mkdir()
    (tmp_path / "scenes.csv").write_text("scene_id,last_modified,uuid,hf_revision\n" + "".join(
        f"clipgt-{clip},1,scene-{i},r1\n" for i, clip in enumerate(clips)))
    for i in range(len(clips)):
        (tmp_path / f"cache/scene-{i}.usdz").write_bytes(b"x")
    monkeypatch.setattr(materialize, "SIM_SCENES", str(tmp_path / "scenes.csv"))
    monkeypatch.setattr(materialize, "USDZ_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(sys, "argv", ["materialize.py", mode, "--clips-file", str(tmp_path / "clips.txt"),
                                      "--root", str(tmp_path), "--out", str(tmp_path / "served")])
    materialize.main()
    manifest = json.loads((tmp_path / "served/manifest.json").read_text())
    served = [row if isinstance(row, str) else row["clip_id"] for row in manifest["served"]]
    expect(served == [KEPT, OTHER], f"served {served}")
    expect(manifest.get("withdrawn") == sorted([REMOVED, UNLISTED]), f"the manifest says {manifest}")
    expect("skipping 2 clip(s)" in capsys.readouterr().out, "it does not say that clips were left out")
    files = {p.name for p in (tmp_path / "served").iterdir()} - {"manifest.json"}
    expect(files == ({"clips.txt"} if mode == "openloop" else {"scene-0.usdz", "scene-2.usdz"}), f"files {files}")


# ── the input of a HUGSIM twin ───────────────────────────────────────────────────────────

@pytest.fixture
def ncore_clip(tmp_path, monkeypatch):
    """A clip as NCore serves it, and a function that runs a script of hugsim/pai on it.

    The front camera takes 30 pictures a second, and every third one is a sample. The other
    cameras finish 2 ms before it. The LiDAR finishes a sweep 10 ms before the first sample and
    20 ms after each one, and the box of an actor is known 40 ms before each one."""
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    pytest.importorskip("scipy")
    front = 1_000_000 + 33_333 * np.arange(31)
    samples = front[::3]
    x, y = np.meshgrid(np.arange(-7.0, 11.0), np.arange(-5.0, 6.0))
    street = np.stack([x.ravel(), y.ravel(), 0 * x.ravel()], 1)

    class Sensor:
        model_parameters = None

        def __init__(self, ends, mounting):
            self.frames_timestamps_us = np.stack([ends - 20_000, ends], 1).astype(np.uint64)
            self.frames_count, self.T_sensor_rig, self.read = len(ends), mounting, []

        def get_frames_T_sensor_target(self, target, frames):
            return np.tile(np.eye(4), (len(frames), 1, 1))

        def get_frame_image_array(self, frame):
            return np.full((8, 8, 3), 8 * frame, np.uint8)

        def get_frame_point_cloud(self, frame, **options):
            self.read.append(frame)
            return types.SimpleNamespace(xyz_m_end=street)

    looks_ahead = np.array([[0, 0, 1.0, 1.7], [-1.0, 0, 0, 0], [0, -1.0, 0, 1.5], [0, 0, 0, 1.0]])
    lidar = Sensor(np.concatenate([[samples[0] - 10_000], samples[:-1] + 20_000]), np.eye(4))
    boxes = [types.SimpleNamespace(
        reference_frame_id="lidar", reference_frame_timestamp_us=t, timestamp_us=t, track_id="actor",
        class_id="automobile", bbox3=types.SimpleNamespace(centroid=(100.0 + k, 0.0, 1.0), rot=(0, 0, 0),
                                                           dim=(4.0, 2.0, 2.0)))
             for k, t in enumerate(samples - 40_000)]
    clip = types.SimpleNamespace(
        sequence_id="clip", lidar_ids=["lidar_top_360fov"], get_lidar_sensor=lambda name: lidar,
        get_camera_sensor=lambda name: Sensor(front - (0 if name == CAMERA else 2_000), looks_ahead),
        get_cuboid_track_observations=lambda: boxes,
        pose_graph=types.SimpleNamespace(evaluate_poses=lambda source, target, times: np.eye(4)[None]))
    for name, contents in (
        ("torch", {"Tensor": type("Tensor", (), {})}), ("upath", {"UPath": str}),
        ("tqdm", {"tqdm": lambda items, **options: items}),
        ("ncore", {}), ("ncore.impl", {}), ("ncore.impl.data", {}), ("ncore.impl.data.v4", {}),
        ("ncore.impl.data.v4.compat", {"SequenceLoaderV4": lambda reader: clip}),
        ("ncore.impl.data.v4.components", {"SequenceComponentGroupsReader": list}),
        ("ncore.impl.sensors", {}), ("ncore.impl.sensors.camera", {"FThetaCameraModel": None}),
    ):
        module = types.ModuleType(name)
        vars(module).update(contents)
        monkeypatch.setitem(sys.modules, name, module)

    def run(script, *arguments, **replaced):
        spec = importlib.util.spec_from_file_location("hugsim_" + script, LAKEHOUSE /
                                                      f"evaluation/hugsim/pai/{script}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        vars(module).update(replaced)
        monkeypatch.setattr(sys, "argv", [script, "--ncore", "clip.json", *map(str, arguments)])
        module.main()

    return types.SimpleNamespace(run=run, lidar=lidar, samples=samples, out=tmp_path / "twin")


class Unrectified:
    """Stands in for the resampling to a pinhole camera: leaves the picture as it is."""
    W = H = 8
    fx = fy = cx = cy = hfov_deg = valid_frac = 1.0

    def __init__(self, *arguments):
        pass

    def __call__(self, image):
        return image

    def K4(self):
        return pytest.importorskip("numpy").eye(4)


def test_twin_input_takes_the_frames_nearest_to_a_sample(ncore_clip):
    np = pytest.importorskip("numpy")
    cv2 = pytest.importorskip("cv2")
    ncore_clip.run("load_ncore", "--out", ncore_clip.out, Rectifier=Unrectified)
    for camera in ("CAM_FRONT", "CAM_BACK"):
        frames = [round(cv2.imread(str(path)).mean() / 8)
                  for path in sorted((ncore_clip.out / "images" / camera).glob("*.jpg"))]
        expect(frames == list(range(0, 31, 3)), f"{camera}: frames {frames}")
    expect(ncore_clip.lidar.read == [0], f"the ground comes from sweep {ncore_clip.lidar.read}")
    meta = json.loads((ncore_clip.out / "meta_data.json").read_text())
    boxes = [frame["dynamics"]["actor"][0][3] - 100 if frame["dynamics"] else None
             for frame in meta["frames"][::6]]
    expect(boxes == list(range(11)), f"boxes of the actor: {boxes}")

    matched = []

    class Sample:
        def __init__(self, source, frames):
            self.time = frames[0]["timestamp"]

        def look_up(self, points):
            matched.append(self.time)
            return np.arange(len(points)) % 3, np.zeros((len(points), 3), np.uint8)

    ncore_clip.run("lidar_points", "--src", ncore_clip.out, "--out", ncore_clip.out.with_name("seeded"), Sample=Sample)
    times = (ncore_clip.samples - ncore_clip.samples[0]) / 1e6
    expect(matched == pytest.approx([times[0], *times[:-1]]), f"samples of the sweeps: {matched}")


# ── what goes to the cluster, and the lists of clips it is chosen from ───────────────────

CAMERA = "camera_front_wide_120fov"
KEPT = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000b"
UNLISTED = "00000000-0000-4000-8000-00000000000c"       # on a list that an audit of the copy wrote


def copy_of_the_dataset(root, clips):
    for clip in clips:
        for path in (f"camera/{CAMERA}/{CAMERA}.chunk_0007/{clip}.{CAMERA}.mp4",
                     f"labels/egomotion/egomotion.chunk_0007/{clip}.egomotion.parquet"):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(b"x")
    return root


def audited(root):
    (root / ".withdrawn").mkdir()
    (root / ".withdrawn/not_in_index.csv").write_text(f"clip_id\n{UNLISTED}\n")


@pytest.fixture
def cluster_job(tmp_path):
    """eval.sbatch on a machine that has a node's folders and stand-ins for its programs."""
    home, tools = tmp_path / "home", tmp_path / "tools"
    evaluation, calls = home / "alpamayo_eval", tmp_path / "calls"
    for folder in (evaluation / "evaluation", evaluation / "nvidia_ingestion", tools):
        folder.mkdir(parents=True)
    (evaluation / ".hf_token").write_text("token")
    for name in ("withdrawn.py", "withdrawn_clips.csv"):
        shutil.copy(LAKEHOUSE / "nvidia_ingestion" / name, evaluation / "nvidia_ingestion")
    shutil.copytree(LAKEHOUSE / "evaluation/registry", evaluation / "evaluation/registry")
    for name, body in {
        "hostname": "echo hpc-pr-a-pod12", "nvidia-smi": ":",
        "singularity": 'while [ "$1" != bash ]; do shift; done; exec "$@"',
        "python": f'printf "%s\\n" "$@" > "{calls}"',       # the last call is run_eval.py
    }.items():
        (tools / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (tools / name).chmod(0o755)
    script = tmp_path / "eval.sbatch"
    text = (LAKEHOUSE / "evaluation/cluster/eval.sbatch").read_text()
    script.write_text(text.replace("/scratch/autodr_test", str(home)))

    def run(**variables):
        calls.unlink(missing_ok=True)
        done = subprocess.run(["bash", str(script)], cwd=tmp_path, capture_output=True, text=True,
                              env={"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(home), **variables})
        return done, calls.read_text().splitlines() if calls.exists() else []

    return types.SimpleNamespace(run=run, home=home, files=evaluation)


def test_cluster_job_takes_a_list_of_clips(cluster_job):
    clips = cluster_job.home / "my clips.txt"
    clips.write_text(KEPT + "\n")
    done, arguments = cluster_job.run(CLIPS_FILE=str(clips))
    expect(done.returncode == 0 and arguments[:1] == ["run_eval.py"], done.stderr + done.stdout)
    given = arguments[arguments.index("--policy") + 2:arguments.index("--workers")]
    expect(given == ["--clips-file", str(clips)], f"run_eval.py gets {given}")
    for variables, limit in (({}, "60"), ({"LIMIT": "7"}, "7")):
        _, arguments = cluster_job.run(**variables)
        given = arguments[arguments.index("--policy") + 2:arguments.index("--workers")]
        expect(given == ["--limit", limit], f"run_eval.py gets {given}")
    done, arguments = cluster_job.run(CLIPS_FILE="missing.txt")
    expect(done.returncode != 0 and not arguments and "missing.txt" in done.stdout, "ran without its list")


@pytest.mark.parametrize("name", ["nvidia_ingestion/withdrawn.py", "nvidia_ingestion/withdrawn_clips.csv", "evaluation/registry/policies",
                                  "evaluation/registry/datasets", "evaluation/registry/cameras"])
def test_cluster_job_needs_the_list_of_withdrawn_clips_and_the_sheets(cluster_job, name):
    missing = cluster_job.files / name
    shutil.rmtree(missing) if missing.is_dir() else missing.unlink()
    done, arguments = cluster_job.run()
    expect(done.returncode != 0 and not arguments, f"the evaluation was started without {name}")
    expect(name in done.stdout, f"it does not say what is missing: {done.stdout}")


def test_staged_slice_leaves_out_withdrawn_clips(tmp_path, evaluation, monkeypatch, capsys):
    pytest.importorskip("pyarrow")
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "evaluation/cluster"))
    import adapters
    import stage_slice

    root = copy_of_the_dataset(tmp_path / "dataset", [KEPT, OTHER, REMOVED, UNLISTED])
    audited(root)
    monkeypatch.setattr(stage_slice.adapters, "get_adapter", lambda name: adapters.NvidiaAdapter(str(root)))
    (tmp_path / "clips.txt").write_text("\n".join([REMOVED, UNLISTED, KEPT, OTHER]) + "\n")
    monkeypatch.setattr(sys, "argv", ["stage_slice.py", "--clips-file", str(tmp_path / "clips.txt"),
                                      "--limit", "2", "--out", str(tmp_path / "slice.tar")])
    stage_slice.main()
    with tarfile.open(tmp_path / "slice.tar") as tar:
        staged = {os.path.basename(name).split(".")[0] for name in tar.getnames()}
    expect(staged == {KEPT, OTHER}, f"staged {sorted(staged)}")
    expect("skipping 2 clip(s)" in capsys.readouterr().out, "it does not say that clips were left out")


@pytest.fixture
def scorer(tmp_path, monkeypatch):
    """planning/cosmos3_reason/cosmos3_scorer.py without the packages its model needs."""
    for name in ("cv2", "numpy", "torch", "torch.nn", "torch.nn.functional"):
        monkeypatch.setitem(sys.modules, name, mock.MagicMock())
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "planning/cosmos3_reason"))
    monkeypatch.delitem(sys.modules, "cosmos3_scorer", raising=False)
    import cosmos3_scorer

    monkeypatch.setattr(cosmos3_scorer, "_INDEX", str(tmp_path / "clip_index.json"))

    def clips(root):
        monkeypatch.setattr(cosmos3_scorer, "ROOT", str(root))
        cosmos3_scorer.clip_index.cache_clear()             # each call is a new process
        return cosmos3_scorer.clip_index()

    yield types.SimpleNamespace(clips=clips, module=cosmos3_scorer, index=tmp_path / "clip_index.json")
    sys.modules.pop("cosmos3_scorer", None)


def test_clip_index_is_kept_per_dataset(tmp_path, scorer):
    first = copy_of_the_dataset(tmp_path / "first", [KEPT, REMOVED])
    second = copy_of_the_dataset(tmp_path / "second", [OTHER])
    (tmp_path / "unmounted").mkdir()
    video = str(first / f"camera/{CAMERA}/{CAMERA}.chunk_0007/{KEPT}.{CAMERA}.mp4")

    scorer.index.write_text(json.dumps({UNLISTED: "/elsewhere/camera/x.chunk_0001/x.mp4"}))
    expect(scorer.clips(first) == {KEPT: video}, "the index of another copy, or a withdrawn clip")
    expect(set(scorer.clips(second)) == {OTHER}, "the clips of the first root were served for the second")
    expect(scorer.clips(tmp_path / "unmounted") == {}, "clips of a dataset that is not there")
    stored = json.loads(scorer.index.read_text())
    expect({root: set(clips) for root, clips in stored.items()}
           == {os.path.realpath(first): {KEPT, REMOVED}, os.path.realpath(second): {OTHER}},
           f"the file holds {stored}")
    expect([p.name for p in tmp_path.glob("clip_index.json*")] == ["clip_index.json"], "left a temporary file")

    copy_of_the_dataset(tmp_path / "unmounted", [KEPT])
    expect(set(scorer.clips(tmp_path / "unmounted")) == {KEPT}, "an empty listing was remembered")


def test_scorer_reads_no_withdrawn_clip(tmp_path, scorer, monkeypatch):
    root = copy_of_the_dataset(tmp_path / "dataset", [KEPT, REMOVED, UNLISTED])
    expect(set(scorer.clips(root)) == {KEPT, UNLISTED}, "a clip on the tracked list is served")
    audited(root)                                   # the index is cached by now
    expect(set(scorer.clips(root)) == {KEPT}, "a clip removed after the index was cached is served")
    with pytest.raises(FileNotFoundError):
        scorer.module.load_frames(UNLISTED)
    from nvidia_ingestion import withdrawn
    monkeypatch.setattr(withdrawn, "TRACKED_LIST", str(tmp_path / "missing.csv"))
    with pytest.raises(SystemExit, match="missing.csv"):    # not an Exception: the runners skip those
        scorer.clips(root)


def test_slice_is_planned_from_the_index_of_one_dataset(tmp_path):
    def entry(root, clips):
        return {clip: f"{root}/camera/{CAMERA}/{CAMERA}.chunk_0007/{clip}.{CAMERA}.mp4" for clip in clips}

    many = [f"{i:08d}-0000-4000-8000-000000000000" for i in range(3)]
    first, second = os.path.realpath(tmp_path / "first"), os.path.realpath(tmp_path / "second")
    os.makedirs(first)
    audited(tmp_path / "first")

    def plan(index, *extra):
        (tmp_path / "index.json").write_text(json.dumps(index))
        done = subprocess.run(
            [sys.executable, str(LAKEHOUSE / "evaluation/cluster/plan_slice.py"), "--chunks", "1",
             "--per-chunk", "3", "--index", str(tmp_path / "index.json"),
             "--out", str(tmp_path / "manifest.json"), *extra], capture_output=True, text=True)
        clips = json.loads((tmp_path / "manifest.json").read_text())["clips"] if not done.returncode else None
        return clips, done.stdout + done.stderr

    clips, out = plan({first: entry(first, [*many, REMOVED, UNLISTED])})
    expect(clips == many and "WARNING" not in out, f"{clips} {out}")
    both = {first: entry(first, many), second: entry(second, [KEPT, OTHER, UNLISTED])}
    clips, out = plan(both, "--dataset-root", second)
    expect(clips == [KEPT, OTHER, UNLISTED], f"{clips} {out}")
    for extra, named in (((), "--dataset-root"), (("--dataset-root", str(tmp_path)), str(tmp_path))):
        clips, out = plan(both, *extra)
        expect(clips is None and named in out and first in out and "Traceback" not in out, out)
    clips, out = plan(entry(first, many))
    expect(clips == many and "WARNING" in out, f"an index that names no dataset was used without a word: {out}")
