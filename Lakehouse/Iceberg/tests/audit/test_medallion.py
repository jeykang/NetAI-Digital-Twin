import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from .contracts import expect


def table_name(cfg, layer, table):
    return (
        f"{cfg.spark_catalog_name}.{getattr(cfg.nvidia, 'namespace_' + layer)}.{table}"
    )


@pytest.fixture
def midnight_scorers(spark_tables):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer

    spark, cfg = spark_tables
    for layer, name, fields in (
        ("silver", "Clip", "'session_chunk_0001' session_id"),
        ("silver", "Camera", "'front' camera_name"),
        ("bronze", "aux_sensor_presence", "true radar_front"),
        ("bronze", "aux_egomotion", "1234 timestamp"),
        ("bronze", "aux_data_collection", "0 hour_of_day"),
    ):
        spark.sql(
            f"CREATE TABLE {table_name(cfg, layer, name)} USING parquet AS "
            f"SELECT 'midnight-clip' clip_id, {fields}"
        )
    return lambda backend: EdgeCaseScorer(spark, cfg, backend)


# Audit regression M10
def test_midnight_scores_as_night(midnight_scorers):
    import json
    from nvidia_ingestion.edge_case_scorer import MetadataBackend

    scores = midnight_scorers(MetadataBackend()).score_all_clips()
    detail = json.loads(scores.first().detail)
    observed = (detail["hour"], detail["sub_scores"]["time_of_day"])
    expect(observed == (0, 1.0), f"midnight was scored as {observed}")


# Audit regression M11
def test_dummy_backend_returns_score_for_the_input_clip(midnight_scorers):
    from nvidia_ingestion.edge_case_scorer import DummyBackend
    from pyspark.errors import PySparkValueError

    try:
        rows = (
            midnight_scorers(DummyBackend())
            .score_all_clips()
            .select("clip_id")
            .collect()
        )
    except PySparkValueError as exc:
        if exc.getErrorClass() != "LENGTH_SHOULD_BE_THE_SAME":
            raise
        expect(False, "per-clip output row does not fit the declared score schema")
    expect([r.clip_id for r in rows] == ["midnight-clip"], "input clip has no score")


def _scoring_inputs(spark, cfg, clips, order="ASC", conflict=True, silver=True):
    """Silver Clip + Bronze aux tables for `clips` = [(clip_id, hour, month, country)],
    written in the given row order, plus a conflict shard so the clips are covered."""
    values = ", ".join(
        f"('{c}', {'NULL' if h is None else h}, {'NULL' if m is None else m}, '{co}')"
        for c, h, m, co in clips
    )
    src = f"(SELECT * FROM VALUES {values} AS t(clip_id, hour_of_day, month, country) ORDER BY clip_id {order})"
    for layer, name, select in (
        ("silver" if silver else "bronze", "Clip", "clip_id, 'session_chunk_0001' session_id"),
        ("bronze", "aux_data_collection", "clip_id, hour_of_day, month, country"),
        ("bronze", "aux_sensor_presence", "clip_id, true radar_front"),
        ("bronze", "aux_egomotion", "clip_id, 1234 timestamp"),
    ):
        table = table_name(cfg, layer, name)
        spark.sql(f"DROP TABLE IF EXISTS {table}")
        spark.sql(f"CREATE TABLE {table} USING parquet AS SELECT {select} FROM {src}")
    if conflict:
        rows = [(c, (i + 1) / (len(clips) + 1)) for i, (c, *_rest) in enumerate(sorted(clips))]
        spark.createDataFrame(rows, "clip_id string, conflict_score double").coalesce(1).write.mode(
            "overwrite"
        ).parquet(cfg.nvidia.source_path + "/.conflict")


def _details(scores):
    import json

    return {r.clip_id: (r, json.loads(r.detail)) for r in scores.collect()}


# Review finding: rank normalization broke ties by row order
def test_tied_clips_share_a_rank_whatever_the_row_order(spark_tables):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend, rank_normalize

    expect(
        rank_normalize([1.0, 0.2, 1.0, 0.2, 0.5]) == [0.875, 0.125, 0.875, 0.125, 0.5],
        f"tied values got {rank_normalize([1.0, 0.2, 1.0, 0.2, 0.5])}",
    )
    spark, cfg = spark_tables
    clips = [(f"night-{i}", 2, 11, "Germany") for i in range(4)] + [
        (f"noon-{i}", 12, 6, "Germany") for i in range(4)
    ]
    runs = []
    for order in ("ASC", "DESC"):
        _scoring_inputs(spark, cfg, clips, order=order)
        scored = _details(EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips())
        runs.append(
            {c: (row.difficulty_camera, d["sub_scores"]["perceptual_camera_axis"]) for c, (row, d) in scored.items()}
        )
    expect(runs[0] == runs[1], f"scores changed with the row order: {runs}")
    night_ranks = {v[1] for c, v in runs[0].items() if c.startswith("night")}
    expect(len(night_ranks) == 1, f"equally dark clips got different ranks: {sorted(night_ranks)}")


# Review findings: hour_of_day taken at face value; hour table ignores month and latitude
def test_darkness_follows_the_sun_and_the_footage_not_the_hour_label(spark_tables):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = spark_tables
    clips = [
        ("june-dawn", 5, 6, "Germany"),          # 05:30 in June: the sun is up
        ("december-dusk", 17, 12, "Germany"),    # 17:30 in December: night
        ("no-time", 0, 1, "United States"),      # placeholder: time not recorded
        ("no-time-bright", 0, 1, "United States"),
        ("midnight-bright", 0, 8, "United States"),
        ("noon-tunnel", 12, 6, "Germany"),
        ("no-hour", None, None, "Germany"),
    ]
    _scoring_inputs(spark, cfg, clips)
    sky = [("no-time-bright", 160.0), ("midnight-bright", 150.0), ("noon-tunnel", 12.0), ("june-dawn", None)]
    spark.createDataFrame(sky, "clip_id string, sky_value double").coalesce(1).write.parquet(
        cfg.nvidia.source_path + "/.sky"
    )
    scored = _details(EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips())
    seen = {c: (d["darkness_source"], d["sub_scores"]["time_of_day"]) for c, (_, d) in scored.items()}
    expect(seen["june-dawn"][0] == "sun" and seen["june-dawn"][1] < 0.3, f"June dawn: {seen['june-dawn']}")
    expect(seen["december-dusk"] == ("sun", 1.0), f"December dusk: {seen['december-dusk']}")
    expect(seen["no-time"] == ("unknown", 0.2), f"placeholder time: {seen['no-time']}")
    expect(seen["no-time-bright"] == ("footage", 0.2), f"placeholder, bright sky: {seen['no-time-bright']}")
    expect(seen["midnight-bright"] == ("footage", 0.2), f"bright sky at hour 0: {seen['midnight-bright']}")
    expect(seen["noon-tunnel"] == ("footage", 1.0), f"dark footage at noon: {seen['noon-tunnel']}")
    expect(seen["no-hour"] == ("unknown", 0.2), f"missing hour: {seen['no-hour']}")
    expect(scored["no-hour"][1]["hour"] is None, "a missing hour was stored as a clock hour")


# Review finding: Gold scoring swallowed missing or unreadable inputs
def test_unreadable_score_shard_stops_scoring(spark_tables):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend, ScoreInputError

    spark, cfg = spark_tables
    _scoring_inputs(spark, cfg, [("clip-a", 12, 6, "Germany")])
    shard = Path(cfg.nvidia.source_path) / ".conflict" / "truncated.parquet"
    shard.write_bytes(b"PAR1 this file was cut off")
    with pytest.raises(ScoreInputError, match="conflict scores"):
        EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips()
    shard.unlink()
    # a signal that was never produced is still optional
    for name in (".conflict", ".perception", ".planning", ".sky"):
        expect(not (Path(cfg.nvidia.source_path) / name).exists() or name == ".conflict", name)
    scores = EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips()
    expect(scores.count() == 1, "scoring failed although only optional inputs were absent")


def _score_files(cfg, folder, files):
    """Write `files` = {file name: {column: values}} into the signal folder `folder`."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    path = Path(cfg.nvidia.source_path) / folder
    path.mkdir(exist_ok=True)
    for name, columns in files.items():
        pq.write_table(columns if isinstance(columns, pa.Table) else pa.table(columns), path / name)


def test_score_file_without_rows_counts_as_absent(spark_tables, capsys):
    """A runner that had nothing to score used to leave a file without a single column."""
    pa = pytest.importorskip("pyarrow")
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = spark_tables
    _scoring_inputs(spark, cfg, [("clip-a", 12, 6, "Germany")], conflict=False)
    _score_files(cfg, ".conflict", {"conflict_shard_00_of_01.parquet": pa.Table.from_pylist([])})
    _score_files(cfg, ".planning", {"planning_shard_00_of_01.parquet": {
        "clip_id": pa.array([], pa.string()), "planning_score": pa.array([], pa.float64())}})
    _score_files(cfg, ".perception", {"bevfusion_shard_00_of_01.parquet": {
        "clip_id": ["clip-a"], "perception_score": [0.4], "mean_max_conf": [0.7]}})
    row = EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips().first()
    expect(row.sensor_covered and row.perception_score == 0.4, f"scored without the other signal: {row}")
    out = capsys.readouterr().out
    for name in ("conflict_shard_00_of_01.parquet", "planning_shard_00_of_01.parquet"):
        expect(any("[WARN]" in line and name in line and "counts as absent" in line for line in out.splitlines()),
               f"nothing says that {name} is empty:\n{out}")
    expect("No conflict scores found" in out and "No planning scores found" in out, out)


def test_the_log_names_the_score_file_that_counts(spark_tables, capsys):
    """The last file by name wins. planning/diffusiondrive/finalize.sh relies on it: its
    *_of_02 files come after the *_of_01 file of planning/runner.py, which goes on
    counting for the clips that they lack. Where nobody meant it, the log shows it."""
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = spark_tables
    clips = [f"clip-{i}" for i in range(4)]
    _scoring_inputs(spark, cfg, [(c, 12, 6, "Germany") for c in clips])
    _score_files(cfg, ".planning", {
        "aborted_run.parquet": {"clip_id": clips[:2], "planning_score": [0.1, 0.1]},
        "planning_shard_00_of_01.parquet": {"clip_id": clips, "planning_score": [0.2] * 4},
        "planning_shard_00_of_02.parquet": {"clip_id": clips[:1], "planning_score": [0.3]},
        "planning_shard_01_of_02.parquet": {"clip_id": clips[2:3], "planning_score": [0.4]},
    })
    # shards that share no clip: nothing to choose between, and nothing to say
    _score_files(cfg, ".sky", {f"sky_{i}.parquet": {"clip_id": [c], "sky_value": [150.0]}
                               for i, c in enumerate(clips)})
    scored = _details(EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips())
    values = [scored[c][1]["sub_scores"]["planning"] for c in clips]
    expect(values == [0.3, 0.2, 0.4, 0.2], f"planning scores: {values}")
    out = [line.strip() for line in capsys.readouterr().out.splitlines()]
    lines = [line for line in out if "several files score the same clips" in line or "values used" in line]
    expect(lines == [
        "[INFO] planning scores: several files score the same clips, and the last file by name counts",
        "aborted_run.parquet: 0 of 2 values used (ignored)",
        "planning_shard_00_of_01.parquet: 2 of 4 values used",
        "planning_shard_00_of_02.parquet: 1 of 1 values used",
        "planning_shard_01_of_02.parquet: 1 of 1 values used",
    ], f"the log says {lines}")


def test_gold_says_when_camera_scores_come_from_swapped_colours(spark_tables, capsys):
    """Scores of earlier versions stay in use until the runner has replaced them."""
    pa = pytest.importorskip("pyarrow")
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = spark_tables
    clips = ["clip-a", "clip-b"]
    _scoring_inputs(spark, cfg, [(c, 12, 6, "Germany") for c in clips])
    scores = {"clip_id": clips, "low_conf": [0.2, 0.9]}
    kinds = {
        "2 of 2": scores,                       # a file without the column
        "1 of 2": {**scores, "bgr_input": pa.array([True, None])},
        None: {**scores, "bgr_input": pa.array([True, True])},
    }
    difficulties = []
    for swapped, columns in kinds.items():
        _score_files(cfg, ".camera_perception", {"camera_gated.parquet": columns})
        spark.catalog.clearCache()
        scored = EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips().collect()
        difficulties.append({r.clip_id: r.difficulty_camera for r in scored})
        said = [line for line in capsys.readouterr().out.splitlines() if "red and blue swapped" in line]
        if swapped is None:
            expect(said == [], f"scores from the right colours are reported: {said}")
        else:
            expect(len(said) == 1 and f"camera low-confidence scores: {swapped} " in said[0]
                   and "planning/camera_perception_runner.py" in said[0]
                   and "planning/write_camera_gated.py" in said[0], f"{swapped}: {said}")
    expect(difficulties[0] == difficulties[1] == difficulties[2], f"the scores changed: {difficulties}")
    # the retired scorer writes to .perception, next to BEVFusion, which is no camera detector
    _score_files(cfg, ".perception", {
        "bevfusion_shard_00_of_01.parquet": {"clip_id": ["clip-a"], "perception_score": [0.4]},
        "perception_shard_00_of_01.parquet": {"clip_id": ["clip-b"], "perception_score": [0.4],
                                              "yolo_model": ["yolov8n.pt"]}})
    EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips()
    said = [line for line in capsys.readouterr().out.splitlines() if "red and blue swapped" in line]
    expect(len(said) == 1 and "perception scores: 1 of 2 " in said[0]
           and "nvidia_ingestion/camera_perception_scorer.py" in said[0], f"legacy scores: {said}")


def test_gold_scoring_reads_bronze_only_when_asked(spark_tables):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = spark_tables
    _scoring_inputs(spark, cfg, [("clip-a", 12, 6, "Germany")], silver=False)
    with pytest.raises(RuntimeError, match="Gold is selected from Silver"):
        EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips()
    cfg.nvidia.gold_allow_bronze = True
    scores = EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips()
    expect(scores.count() == 1, "the explicit Bronze opt-in scored nothing")


def test_other_catalog_errors_do_not_fall_back_to_bronze(spark_tables, monkeypatch):
    from pyspark.errors import AnalysisException
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = spark_tables
    _scoring_inputs(spark, cfg, [("clip-a", 12, 6, "Germany")], silver=False)
    cfg.nvidia.gold_allow_bronze = True
    silver_clip = table_name(cfg, "silver", "Clip")
    real_table = spark.table

    def flaky(name):
        if name == silver_clip:
            raise AnalysisException("catalog request timed out")
        return real_table(name)

    monkeypatch.setattr(spark, "table", flaky)
    with pytest.raises(AnalysisException, match="timed out"):
        EdgeCaseScorer(spark, cfg, MetadataBackend()).score_all_clips()


def test_a_silver_view_that_misses_its_table_is_no_reason_to_read_bronze(view_catalog):
    """Spark names a view whose table is gone with the error of a view that never was."""
    from pyspark.errors import AnalysisException
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = view_catalog
    _scoring_inputs(spark, cfg, [("clip-a", 12, 6, "Germany"), ("broken", 12, 6, "Germany")], silver=False)
    report = table_name(cfg, "silver", "quality_report")
    spark.sql(f"CREATE TABLE {report} USING iceberg AS SELECT 'broken' clip_id, 'FAIL' status")
    spark.sql(f"CREATE VIEW {table_name(cfg, 'silver', 'Clip')} AS SELECT * FROM {table_name(cfg, 'bronze', 'Clip')} "
              f"WHERE clip_id NOT IN (SELECT clip_id FROM {report})")
    cfg.nvidia.gold_allow_bronze = True
    scorer = EdgeCaseScorer(spark, cfg, MetadataBackend())
    expect([r.clip_id for r in scorer.score_all_clips().collect()] == ["clip-a"], "Silver was not read")
    spark.sql(f"DROP TABLE {report}")
    with pytest.raises(AnalysisException, match="quality_report"):
        scorer.score_all_clips()


# Review finding: per-clip backends scored the whole index as sensor-covered
def test_per_clip_backend_scores_only_clips_with_sensor_rows(spark_tables):
    from nvidia_ingestion.edge_case_scorer import DummyBackend, EdgeCaseScorer

    spark, cfg = spark_tables
    _scoring_inputs(
        spark, cfg, [(c, 12, 6, "Germany") for c in ("on-disk", "catalog-only-1", "catalog-only-2")]
    )
    spark.sql(
        f"CREATE TABLE {table_name(cfg, 'silver', 'Camera')} USING parquet AS "
        "SELECT 'on-disk' clip_id, 'front' camera_name"
    )
    rows = EdgeCaseScorer(spark, cfg, DummyBackend()).score_all_clips().collect()
    expect(
        [(r.clip_id, r.sensor_covered) for r in rows] == [("on-disk", True)],
        f"scored {[r.clip_id for r in rows]}",
    )


# Review finding: a Gold view that failed to rebuild was reported as success
def test_failed_gold_view_is_an_error(iceberg, monkeypatch):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, GoldViewError, MetadataBackend

    spark, cfg = iceberg
    views_ns = "spark_catalog." + cfg.nvidia.namespace_gold
    spark.sql(f"CREATE NAMESPACE {views_ns}")
    for name in ("Clip", "Camera"):
        spark.createDataFrame(
            [(f"clip-{i}",) for i in range(10)], "clip_id string"
        ).writeTo(table_name(cfg, "silver", name)).using("iceberg").create()
    scorer = EdgeCaseScorer(spark, cfg, MetadataBackend())
    # the local Iceberg catalog has no views: keep clip_scores there, views in the session catalog
    scores_table = table_name(cfg, "gold", "clip_scores")
    monkeypatch.setattr(
        scorer, "_gold", lambda t: scores_table if t == "clip_scores" else f"{views_ns}.{t}"
    )
    scores = spark.createDataFrame(
        [(f"clip-{i}", i / 10, i / 10, i / 10, 0.0, None, "metadata", "{}", "t", True) for i in range(10)],
        "clip_id string, difficulty_score double, difficulty_camera double, difficulty_lidar double, "
        "scene_score double, perception_score double, backend string, detail string, scored_at string, "
        "sensor_covered boolean",
    )
    # percentile_approx(0.8) over 0.0..0.9 is 0.7, and the cut keeps scores >= it
    results = scorer.build_gold_subset(scores, top_pct=20.0)
    expect(results == {"Camera": 3, "Clip": 3}, f"Gold views: {results}")

    real_sql = spark.sql

    def failing(statement, *args, **kwargs):
        if statement.startswith("CREATE OR REPLACE VIEW") and ".Camera " in statement:
            raise RuntimeError("catalog request timed out")
        return real_sql(statement, *args, **kwargs)

    monkeypatch.setattr(spark, "sql", failing)
    with pytest.raises(GoldViewError, match="Camera") as failure:
        scorer.build_gold_subset(scores, top_pct=50.0)
    expect(failure.value.results == {"Camera": -1, "Clip": 6}, f"reported {failure.value.results}")


# The catalog of 2026-10 still held Gold views from the first scorer runs, which had
# mirrored Bronze: they selected clips by a June threshold on another axis, from the
# scores written in July. A view the builder can no longer rebuild must not outlive a run.
def test_gold_views_of_earlier_runs_do_not_keep_their_threshold(view_catalog, capsys):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = view_catalog
    for name in ("Clip", "Camera"):
        spark.createDataFrame([(f"clip-{i}",) for i in range(10)], "clip_id string").writeTo(
            table_name(cfg, "bronze", name)).using("iceberg").create()
        spark.sql(f"CREATE VIEW {table_name(cfg, 'silver', name)} AS "
                  f"SELECT * FROM {table_name(cfg, 'bronze', name)}")
    collection = table_name(cfg, "bronze", "aux_data_collection")
    spark.createDataFrame([(f"clip-{i}", "Germany") for i in range(10)],
                          "clip_id string, country string").writeTo(collection).using("iceberg").create()
    scores_table = table_name(cfg, "gold", "clip_scores")
    scores = spark.createDataFrame(
        [(f"clip-{i}", i / 10, i / 10, i / 10, 0.0, None, "metadata", "{}", "t", True) for i in range(10)],
        "clip_id string, difficulty_score double, difficulty_camera double, difficulty_lidar double, "
        "scene_score double, perception_score double, backend string, detail string, scored_at string, "
        "sensor_covered boolean",
    )
    scores.writeTo(scores_table).using("iceberg").create()
    # what the earlier run left: a selection by its own threshold, and a plain mirror
    spark.sql(
        f"CREATE VIEW {table_name(cfg, 'gold', 'aux_data_collection')} AS SELECT s.* FROM {collection} s "
        f"WHERE s.clip_id IN (  SELECT clip_id FROM {scores_table}   "
        "WHERE difficulty_score >= 0.5335526315789474)")
    spark.sql(f"CREATE VIEW {table_name(cfg, 'gold', 'aux_mirror')} AS SELECT * FROM {collection}")
    # views somebody else made: one reads the scores without selecting by them, one
    # selects by a bound of its own, under its own name
    spark.sql(f"CREATE VIEW {table_name(cfg, 'gold', 'score_report')} AS "
              f"SELECT c.country, s.difficulty_camera FROM {collection} c JOIN {scores_table} s "
              "ON c.clip_id = s.clip_id")
    spark.sql(
        f"CREATE VIEW {table_name(cfg, 'gold', 'hardest_collection')} AS SELECT s.* FROM {collection} s "
        f"WHERE s.clip_id IN (SELECT clip_id FROM {scores_table} WHERE difficulty_camera >= 0.8)")

    results = EdgeCaseScorer(spark, cfg, MetadataBackend()).build_gold_subset(scores, top_pct=20.0)
    expect(results == {"Camera": 3, "Clip": 3}, f"Gold views: {results}")
    views = {r[1] for r in spark.sql(
        f"SHOW VIEWS IN {cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}").collect() if not r[2]}
    expect(views == {"Camera", "Clip", "aux_mirror", "hardest_collection", "score_report"},
           f"views in Gold after the run: {sorted(views)}")
    out = capsys.readouterr().out
    expect(out.count("[DROP]") == 1 and "aux_data_collection" in out
           and "difficulty_score >= 0.5335526315789474" in out, "the removed view is not reported")
    expect("aux_mirror, hardest_collection, score_report" in out, "the views left alone are not named")
    expect(spark.table(table_name(cfg, "gold", "score_report")).count() == 10
           and spark.table(table_name(cfg, "gold", "hardest_collection")).count() == 2,
           "a view of somebody else broke")


# Polaris 1.3.0 and 1.5.0, started with their defaults, answered this to every DROP
# VIEW. The run then printed a Java stack trace for each view of an earlier run and
# advised to run Gold scoring again, which could only end the same way.
def polaris_refusal(spark, view):
    from py4j.protocol import Py4JJavaError

    arguments = spark.sparkContext._gateway.new_array(spark._jvm.java.lang.Object, 1)
    arguments[0] = view
    refusal = spark._jvm.org.apache.iceberg.exceptions.ForbiddenException(
        "Forbidden: Unable to purge entity: %s. To enable this feature, set the Polaris configuration "
        "DROP_WITH_PURGE_ENABLED or the catalog configuration polaris.config.drop-with-purge.enabled",
        arguments)
    return Py4JJavaError("An error occurred while calling o96.sql.\n", refusal)


def test_a_catalog_that_drops_no_view_is_named_with_its_setting(view_catalog, capsys, monkeypatch):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, GoldViewError, MetadataBackend

    spark, cfg = view_catalog
    spark.createDataFrame([(f"clip-{i}",) for i in range(10)], "clip_id string").writeTo(
        table_name(cfg, "silver", "Clip")).using("iceberg").create()
    scores_table = table_name(cfg, "gold", "clip_scores")
    scores = spark.createDataFrame(
        [(f"clip-{i}", i / 10, i / 10, i / 10, 0.0, None, "metadata", "{}", "t", True) for i in range(10)],
        "clip_id string, difficulty_score double, difficulty_camera double, difficulty_lidar double, "
        "scene_score double, perception_score double, backend string, detail string, scored_at string, "
        "sensor_covered boolean",
    )
    scores.writeTo(scores_table).using("iceberg").create()
    # two of the views the June runs left in the catalog: mirrors of Bronze tables
    for name in ("clip_index", "data_collection"):
        source = table_name(cfg, "bronze", name)
        spark.createDataFrame([(f"clip-{i}",) for i in range(10)], "clip_id string").writeTo(
            source).using("iceberg").create()
        spark.sql(
            f"CREATE VIEW {table_name(cfg, 'gold', name)} AS SELECT s.* FROM {source} s "
            f"WHERE s.clip_id IN (  SELECT clip_id FROM {scores_table}   "
            "WHERE difficulty_score >= 0.5335526315789474)")

    real_sql = spark.sql

    def refusing(statement, *args, **kwargs):
        if statement.startswith("DROP VIEW"):
            raise polaris_refusal(spark, statement.rsplit(".", 1)[1])
        return real_sql(statement, *args, **kwargs)

    monkeypatch.setattr(spark, "sql", refusing)
    with pytest.raises(GoldViewError) as failure:
        EdgeCaseScorer(spark, cfg, MetadataBackend()).build_gold_subset(scores, top_pct=20.0)
    expect(failure.value.results == {"Clip": 3, "clip_index": -1, "data_collection": -1},
           f"reported {failure.value.results}")
    setting = "polaris.features.PURGE_VIEW_METADATA_ON_DROP=false"
    message = str(failure.value)
    expect("2 of 3 Gold views" in message and "clip_index (stale, and the catalog drops no view)" in message
           and message.endswith(f"Start Polaris with {setting}, then run Gold scoring again."),
           f"the error does not say what to change: {message}")
    printed = [line for line in capsys.readouterr().out.splitlines() if "[ERROR]" in line]
    expect(len(printed) == 3 and all(len(line) < 500 for line in printed)
           and sum("ForbiddenException: Forbidden: Unable to purge entity" in line for line in printed) == 2
           and setting in printed[2] and "docker-compose.yml" in printed[2]
           and "DROP_WITH_PURGE_ENABLED, which its message names, also lets it delete" in printed[2],
           f"printed: {printed}")
    # a refusal of another kind keeps its own words and the plain advice
    monkeypatch.setattr(spark, "sql", lambda statement, *a, **k: (_ for _ in ()).throw(
        RuntimeError("catalog request timed out")) if statement.startswith("DROP VIEW")
        else real_sql(statement, *a, **k))
    with pytest.raises(GoldViewError) as failure:
        EdgeCaseScorer(spark, cfg, MetadataBackend()).build_gold_subset(scores, top_pct=20.0)
    message = str(failure.value)
    expect("stale and could not be dropped, RuntimeError: catalog request timed out" in message
           and message.endswith(". Run Gold scoring again.") and "Polaris" not in message,
           f"another failure is put down to the Polaris setting: {message}")


def _score_frame(spark, covered=lambda i: True):
    """Scores 0.0, 0.1 ... 0.9 for clip-0 ... clip-9."""
    return spark.createDataFrame(
        [(f"clip-{i}", i / 10, i / 10, i / 10, 0.0, None, "metadata", "{}", "t", covered(i)) for i in range(10)],
        "clip_id string, difficulty_score double, difficulty_camera double, difficulty_lidar double, "
        "scene_score double, perception_score double, backend string, detail string, scored_at string, "
        "sensor_covered boolean",
    )


def _ten_clips(spark, cfg, layer, *names):
    for name in names:
        spark.createDataFrame([(f"clip-{i}",) for i in range(10)], "clip_id string").writeTo(
            table_name(cfg, layer, name)).using("iceberg").create()


def _gold(spark, cfg):
    """{view name: its clips} of the Gold namespace, and the tables next to them."""
    where = f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}"
    views = [r[1] for r in spark.sql(f"SHOW VIEWS IN {where}").collect() if not r[2]]
    return ({name: sorted(r.clip_id for r in spark.table(f"{where}.{name}").collect()) for name in views},
            [r[1] for r in spark.sql(f"SHOW TABLES IN {where}").collect()])


def test_clips_without_sensor_data_stay_out_of_gold(view_catalog):
    """Clips that are only in the catalogue have scores, and high ones at night, but
    nothing on disk. They neither set the threshold nor get into a Gold view."""
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = view_catalog
    _ten_clips(spark, cfg, "silver", "Clip")
    scores = _score_frame(spark, covered=lambda i: i < 8)
    results = EdgeCaseScorer(spark, cfg, MetadataBackend()).build_gold_subset(scores, top_pct=20.0)
    views, _ = _gold(spark, cfg)
    expect(views == {"Clip": ["clip-6", "clip-7"]} and results == {"Clip": 2},
           f"Gold holds {views}, reported as {results}")


def test_gold_views_are_built_over_bronze_only_when_asked(view_catalog):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = view_catalog
    _ten_clips(spark, cfg, "bronze", "Clip", "Camera")
    scorer = EdgeCaseScorer(spark, cfg, MetadataBackend())
    with pytest.raises(RuntimeError, match="run the Silver stage first"):
        scorer.build_gold_subset(_score_frame(spark), top_pct=20.0)
    views, _ = _gold(spark, cfg)
    expect(views == {}, f"built without Silver: {views}")
    cfg.nvidia.gold_allow_bronze = True
    results = scorer.build_gold_subset(_score_frame(spark), top_pct=20.0)
    hardest = ["clip-7", "clip-8", "clip-9"]
    expect(results == {"Camera": 3, "Clip": 3}
           and _gold(spark, cfg) == ({"Camera": hardest, "Clip": hardest}, ["clip_scores"]),
           f"over Bronze: {results}, {_gold(spark, cfg)}")


def test_silver_with_nothing_but_its_report_counts_as_empty(view_catalog, capsys):
    """A quality check that crashes leaves Silver with its report and without views."""
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend

    spark, cfg = view_catalog
    _ten_clips(spark, cfg, "bronze", "Clip", "Camera")
    cfg.nvidia.gold_allow_bronze = True
    scorer = EdgeCaseScorer(spark, cfg, MetadataBackend())
    scorer.build_gold_subset(_score_frame(spark), top_pct=20.0)

    report = table_name(cfg, "silver", "quality_report")
    spark.sql(f"CREATE TABLE {report} USING iceberg AS SELECT 'clip-1' clip_id, 'FAIL' status")
    spark.sql(f"CREATE VIEW {table_name(cfg, 'silver', '_failed_clips')} AS SELECT clip_id FROM {report}")
    capsys.readouterr()
    results = scorer.build_gold_subset(_score_frame(spark), top_pct=50.0)
    out = capsys.readouterr().out
    before = _gold(spark, cfg)
    expect(set(before[0]) == {"Camera", "Clip"} and results == {"Camera": 6, "Clip": 6},
           f"views in Gold: {sorted(before[0])}, reported as {results}")
    expect("UNFILTERED" in out and "[DROP]" not in out, f"the log says\n{out}")

    scores = table_name(cfg, "gold", "clip_scores")
    written = spark.sql(f"SELECT count(*) n FROM {scores}.snapshots").first().n
    cfg.nvidia.gold_allow_bronze = False
    with pytest.raises(RuntimeError, match="run the Silver stage first"):
        scorer.build_gold_subset(_score_frame(spark), top_pct=20.0)
    expect(_gold(spark, cfg) == before
           and spark.sql(f"SELECT count(*) n FROM {scores}.snapshots").first().n == written,
           "a run that stopped has changed Gold")


def test_a_run_that_can_build_no_view_drops_none(view_catalog, monkeypatch):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, GoldViewError, MetadataBackend
    from nvidia_ingestion.trino_views import ViewWriter

    spark, cfg = view_catalog
    _ten_clips(spark, cfg, "silver", "Clip", "Camera")
    scorer = EdgeCaseScorer(spark, cfg, MetadataBackend())
    scorer.build_gold_subset(_score_frame(spark), top_pct=20.0)
    spark.sql(f"DROP TABLE {table_name(cfg, 'silver', 'Camera')}")

    def refused(*_args):
        raise RuntimeError("catalog is read-only")

    monkeypatch.setattr(ViewWriter, "create_or_replace", refused)
    with pytest.raises(GoldViewError, match="read-only"):
        scorer.build_gold_subset(_score_frame(spark), top_pct=20.0)
    where = f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}"
    left = sorted(r[1] for r in spark.sql(f"SHOW VIEWS IN {where}").collect() if not r[2])
    expect(left == ["Camera", "Clip"], f"views in Gold: {left}")


def test_gold_without_a_signal_stops_and_names_the_folders(view_catalog, monkeypatch, capsys):
    """Without traffic conflict and perception scores no clip is a candidate, and Gold would be
    empty: the usual reason is a dataset folder that is not mounted."""
    from nvidia_ingestion import edge_case_scorer

    spark, cfg = view_catalog
    monkeypatch.setattr(edge_case_scorer, "build_spark_session", lambda *_a, **_k: spark)
    monkeypatch.setattr(edge_case_scorer, "create_namespaces", lambda *_a: None)
    monkeypatch.setattr(spark, "stop", lambda: None)
    clips = [(f"clip-{i}", 12, 6, "Germany") for i in range(4)]
    _scoring_inputs(spark, cfg, clips)
    _scores, results = edge_case_scorer.run_gold_scoring(cfg, top_pct=50.0)
    before = _gold(spark, cfg)
    expect(results["Clip"] == len(before[0]["Clip"]) > 0, f"Gold with scores: {results}, {before}")

    signals = Path(cfg.nvidia.source_path) / ".conflict"
    signals.rename(signals.with_name("elsewhere"))
    capsys.readouterr()
    with pytest.raises(RuntimeError) as stopped:
        edge_case_scorer.run_gold_scoring(cfg, top_pct=50.0)
    message = str(stopped.value)
    expect(f"{signals} (0 parquet files)" in message
           and f"{signals.with_name('.perception')} (0 parquet files)" in message
           and "none of the 4 scored clips" in message, f"the error says: {message}")
    expect("COMPLETE" not in capsys.readouterr().out, "reported as a complete run")
    expect(_gold(spark, cfg) == before, f"Gold changed: {_gold(spark, cfg)} instead of {before}")


# Audit regression M08
def test_silver_excludes_all_failed_clips(spark_tables):
    from nvidia_ingestion.quality_checks import QualityChecker, SilverQualityBuilder

    spark, cfg = spark_tables
    base = "SELECT CAST(id AS STRING) clip_id FROM range(202)"
    sources = {name: base for name in ("Clip", "Camera", "Calibration", "Lidar")}
    sources.update(
        EgoMotion=base + " WHERE id >= 101",
        Radar="SELECT CAST(id AS STRING) clip_id, 'front' radar_name FROM range(101)",
        aux_sensor_presence="SELECT CAST(id AS STRING) clip_id, false lidar_top_360fov, "
        "true radar_front FROM range(202)",
    )
    for name, query in sources.items():
        spark.sql(
            f"CREATE TABLE {table_name(cfg, 'bronze', name)} USING parquet AS {query}"
        )
    report = QualityChecker(spark, cfg).run_all_checks(checks=["missing_sensors"])
    report.write.saveAsTable(table_name(cfg, "silver", "quality_report"))
    SilverQualityBuilder(spark, cfg).build_silver_views()
    retained = (
        spark.table(table_name(cfg, "silver", "Clip")).select("clip_id").collect()
    )
    expect(not retained, f"{len(retained)} invalid clips remained in Silver")


WITHDRAWN_CLIP = "a87729de-9b43-4e2c-834c-4695ae82c8e4"


def _bronze_tables(spark, cfg, tables):
    for name, query in tables.items():
        spark.sql(f"CREATE TABLE {table_name(cfg, 'bronze', name)} USING parquet AS {query}")


def _ids(*clip_ids, extra=""):
    values = ", ".join(f"('{c}')" for c in clip_ids)
    return f"SELECT clip_id{extra} FROM VALUES {values} AS t(clip_id)"


# Review finding: clips removed from the index stayed in the Silver sensor views
def test_clips_outside_the_index_fail_and_leave_silver(spark_tables):
    from nvidia_ingestion.quality_checks import QualityChecker, SilverQualityBuilder

    spark, cfg = spark_tables
    _bronze_tables(spark, cfg, {
        "Clip": _ids("kept", "no-presence", WITHDRAWN_CLIP, "never-downloaded"),
        "Camera": _ids("kept", "no-presence", WITHDRAWN_CLIP, "orphan-camera"),
        "Lidar": _ids("kept", "orphan-lidar", "orphan-camera"),
        "Radar": _ids("kept", extra=", 'front' radar_name"),
        "EgoMotion": _ids("kept"),
        "Calibration": _ids("kept", "orphan-calibration"),
        "aux_sensor_presence": _ids("kept", WITHDRAWN_CLIP, "never-downloaded"),
    })
    report = QualityChecker(spark, cfg).run_all_checks(checks=["index"])
    found = {r.clip_id: (r.check_name, r.status, r.detail) for r in report.collect()}
    expect(
        {c: v[:2] for c, v in found.items()} == {
            WITHDRAWN_CLIP: ("withdrawn", "FAIL"),
            "orphan-camera": ("not_in_index", "FAIL"),
            "orphan-lidar": ("not_in_index", "FAIL"),
            "orphan-calibration": ("not_in_index", "FAIL"),
            "no-presence": ("not_in_index", "FAIL"),
        },
        f"index check reported {found}",
    )
    expect("Camera, Lidar" in found["orphan-camera"][2], found["orphan-camera"][2])
    expect("26.12" in found[WITHDRAWN_CLIP][2], found[WITHDRAWN_CLIP][2])

    report.write.saveAsTable(table_name(cfg, "silver", "quality_report"))
    SilverQualityBuilder(spark, cfg).build_silver_views()
    silver = {
        name: sorted(r.clip_id for r in spark.table(table_name(cfg, "silver", name)).collect())
        for name in ("Clip", "Camera", "Lidar", "Calibration")
    }
    expect(
        silver == {"Clip": ["kept", "never-downloaded"], "Camera": ["kept"],
                   "Lidar": ["kept"], "Calibration": ["kept"]},
        f"Silver still holds clips outside the index: {silver}",
    )


# Review finding: a crashed quality check excluded no clips and nobody noticed
def test_crashed_check_is_an_error_for_direct_callers(spark_tables):
    from nvidia_ingestion.quality_checks import QualityCheckError, QualityChecker

    spark, cfg = spark_tables          # no Bronze tables at all: the check cannot run
    checker = QualityChecker(spark, cfg)
    with pytest.raises(QualityCheckError, match="missing_sensors"):
        checker.run_all_checks(checks=["missing_sensors"])
    expect(list(checker.crashed) == ["missing_sensors"], f"crashed: {checker.crashed}")


def test_crashed_check_stops_silver_and_keeps_its_earlier_findings(iceberg, monkeypatch):
    from nvidia_ingestion import quality_checks as quality

    spark, cfg = iceberg
    table = table_name(cfg, "silver", "quality_report")
    earlier = [
        ("clip-A", "missing_sensor", "FAIL", "No Lidar rows", "lidar", "2026-01-01"),
        ("clip-B", "timestamps", "FAIL", "gap", "egomotion", "2026-01-01"),
    ]
    spark.createDataFrame(earlier, quality.QUALITY_SCHEMA).writeTo(table).using("iceberg").create()

    def crash(self):
        raise RuntimeError("aux_sensor_presence has no lidar column")

    finding = quality.QualityResult("clip-C", "not_in_index", "FAIL", "orphan", "index")
    monkeypatch.setattr(quality.QualityChecker, "check_missing_sensors", crash)
    monkeypatch.setattr(quality.QualityChecker, "check_index_membership", lambda self: [finding])
    for name in ("check_timestamps", "check_camera_integrity", "check_schema"):
        monkeypatch.setattr(quality.QualityChecker, name, lambda self: [])
    built = []
    monkeypatch.setattr(
        quality.SilverQualityBuilder, "build_silver_views", lambda self: built.append(1) or {}
    )
    session = spark.newSession()
    monkeypatch.setattr(quality, "build_spark_session", lambda *a, **kw: session)
    monkeypatch.setattr(session, "stop", lambda: None)

    with pytest.raises(quality.QualityCheckError, match="missing_sensors") as failure:
        quality.run_quality_pipeline(config=cfg)
    expect(list(failure.value.crashed) == ["missing_sensors"], f"{failure.value.crashed}")
    rows = sorted((r.clip_id, r.check_name) for r in spark.table(table).collect())
    expect(
        rows == [("clip-A", "missing_sensor"), ("clip-C", "not_in_index")],
        f"after the crash the report holds {rows}",
    )
    expect(not built, "Silver views were rebuilt on a partial report")


# Review finding: the camera check crashed on a Camera row without a file path
def test_camera_check_reports_rows_without_a_path(spark_tables, tmp_path):
    from nvidia_ingestion.quality_checks import QualityChecker

    spark, cfg = spark_tables
    movie = tmp_path / "good.mp4"
    movie.write_bytes(bytes([0, 0, 0, 12]) + b"ftypisom")
    spark.createDataFrame(
        [("orphan", "front", None), ("good", "front", f"file:{movie}"),
         ("gone", "front", f"file:{tmp_path}/gone.mp4")],
        "clip_id string, camera_name string, filename string",
    ).write.saveAsTable(table_name(cfg, "bronze", "Camera"))
    found = {
        r.clip_id: (r.status, r.detail) for r in QualityChecker(spark, cfg).check_camera_integrity()
    }
    expect(
        found == {"orphan": ("WARN", "no mp4 path recorded for this clip"),
                  "gone": ("WARN", "mp4 missing: gone.mp4")},
        f"camera check reported {found}",
    )


def test_camera_path_of_a_clip_outside_the_index_comes_from_its_chunk_directory(iceberg, tmp_path):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from nvidia_ingestion.canonical_bronze import CanonicalBronzeBuilder
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    spark, cfg = iceberg
    sensor = "camera_front_wide_120fov"
    indexed, orphan = "1" * 8 + "-1111-1111-1111-" + "1" * 12, "2" * 8 + "-2222-2222-2222-" + "2" * 12
    chunk_dir = tmp_path / "camera" / sensor / f"{sensor}.chunk_0007"
    chunk_dir.mkdir(parents=True)
    for clip in (indexed, orphan):
        pq.write_table(pa.table({"timestamp": [0, 33_333]}),
                       chunk_dir / f"{clip}.{sensor}.timestamps.parquet")
    BronzeRegistrar(spark, cfg).register_nfs_sensor(
        f"cam_{sensor}_ts", f"camera/{sensor}", suffix_filter=".timestamps.parquet")
    spark.createDataFrame([(indexed, 7)], "clip_id string, chunk long").writeTo(
        table_name(cfg, "bronze", "clip_index")).using("iceberg").create()

    CanonicalBronzeBuilder(spark, cfg).build_camera()
    paths = {
        r.clip_id: r.filename
        for r in spark.table(table_name(cfg, "bronze", "Camera")).select("clip_id", "filename").distinct().collect()
    }
    expected = {clip: f"file:{tmp_path}/camera/{sensor}/{sensor}.chunk_0007/{clip}.{sensor}.mp4"
                for clip in (indexed, orphan)}
    expect(paths == expected, f"Camera.filename: {paths}")


@pytest.mark.parametrize("consumer", ["fusion", "lineage-input"])
# Audit regression M09
def test_uuid_survives_independently_ordered_inputs(iceberg, consumer):
    from nvidia_ingestion.build_gold import NvidiaGoldBuilder
    from cosmos_augmentation.extract import extract_clips

    spark, cfg = iceberg
    a, b = (
        "a" * 8 + "-aaaa-aaaa-aaaa-" + "a" * 12,
        "b" * 8 + "-bbbb-bbbb-bbbb-" + "b" * 12,
    )
    inputs = {
        "clip_index": (
            [(a, 0, "train", True), (b, 0, "test", True)],
            "clip_id string, chunk long, split string, clip_is_valid boolean",
        ),
        "data_collection": ([(b, "B"), (a, "A")], "clip_id string, country string"),
        "sensor_presence": ([(a, True), (b, False)], "clip_id string, camera boolean"),
        "vehicle_dimensions": ([(a, 3.0), (b, 4.0)], "clip_id string, width double"),
    }
    for name, (rows, schema) in inputs.items():
        spark.createDataFrame(rows, schema).coalesce(1).writeTo(
            table_name(cfg, "silver", name)
        ).using("iceberg").create()
    builder = NvidiaGoldBuilder(spark, cfg)
    builder.build_sensor_fusion_clip()
    fqn = table_name(cfg, "gold", "sensor_fusion_clip")
    if consumer == "fusion":
        mapping = {
            r.clip_id: r.country
            for r in spark.table(fqn).select("clip_id", "country").collect()
        }
        expect(
            mapping == {a: "A", b: "B"},
            f"country no longer follows source UUID: {mapping}",
        )
    else:
        # Review finding: the runner read the legacy sensor_fusion_clip table, which the
        # current pipeline never builds. It now takes the Gold selection (the `Clip`
        # view) and joins the Bronze metadata, each stored in its own order, by UUID.
        c = "c" * 8 + "-cccc-cccc-cccc-" + "c" * 12
        spark.sql(f"CREATE NAMESPACE audit.{cfg.nvidia.namespace_bronze}_raw")
        for fqn, rows, schema in (
            (table_name(cfg, "gold", "Clip"), [(b,), (a,), (c,)], "clip_id string"),
            (f"audit.{cfg.nvidia.namespace_bronze}_raw.clip_index",
             [(a, "train", True), (c, "val", False), (b, "test", True)],
             "clip_id string, split string, clip_is_valid boolean"),
            (table_name(cfg, "bronze", "aux_data_collection"),
             [(b, "B", 7, 21), (a, "A", 1, 0)],
             "clip_id string, country string, month int, hour_of_day int"),
        ):
            spark.createDataFrame(rows, schema).coalesce(1).writeTo(fqn).using("iceberg").create()
        cfg.cosmos = SimpleNamespace(max_clips=0)
        records = extract_clips(spark, cfg)
        found = {r.clip_id: (r.split, r.country, r.month, r.hour_of_day) for r in records}
        expect(found == {a: ("train", "A", 1, 0), b: ("test", "B", 7, 21)},
               f"augmentation input no longer follows the source UUID: {found}")
        expect({r.source_table for r in records} == {table_name(cfg, "gold", "Clip")},
               "lineage does not name the Gold selection")
        cfg.cosmos.max_clips = 1
        expect([r.clip_id for r in extract_clips(spark, cfg)] == [a], "the limit is not reproducible")


@pytest.mark.parametrize(
    "dataset", ["quality", "annotations", "generations", "generations-retry"]
)
# Audit regression M07
def test_updates_preserve_authoritative_records(
    iceberg, tmp_path, monkeypatch, dataset
):
    spark, cfg = iceberg
    if dataset == "quality":
        from nvidia_ingestion import quality_checks as quality

        table = table_name(cfg, "silver", "quality_report")
        row = ("clip-A", "timestamps", "FAIL", "one sample", "egomotion", "2026-01-01")
        spark.createDataFrame([row], quality.QUALITY_SCHEMA).writeTo(table).using(
            "iceberg"
        ).create()
        movie = tmp_path / "clip.mp4"
        movie.write_bytes(bytes([0, 0, 0, 12]) + b"ftypisom")
        spark.createDataFrame(
            [("clip-A", "front", str(movie))], ["clip_id", "camera_name", "filename"]
        ).writeTo(table_name(cfg, "bronze", "Camera")).using("iceberg").create()
        session = spark.newSession()
        monkeypatch.setattr(quality, "build_spark_session", lambda *a, **kw: session)
        monkeypatch.setattr(session, "stop", lambda: None)
        quality.run_quality_pipeline(config=cfg, checks=["camera"], build_views=False)
        remaining = spark.table(table).where(
            "clip_id='clip-A' AND check_name='timestamps' AND status='FAIL'"
        )
        expect(
            remaining.count() == 1, "camera-only rerun cleared the timestamp failure"
        )
    elif dataset == "annotations":
        from nvidia_ingestion.canonical_bronze import (
            CanonicalBronzeBuilder,
            _dynamic_object_schema,
        )

        path = tmp_path / "labels/obstacle.offline/chunk"
        row = ("clip-A", "frame-A", "[1]", "vehicle")
        data = spark.createDataFrame([row], _dynamic_object_schema())
        data.write.parquet(str(path))
        table = table_name(cfg, "bronze", "DynamicObject")
        data.writeTo(table).using("iceberg").create()
        CanonicalBronzeBuilder(spark, cfg).build_empties()
        expect(
            tuple(row) in [tuple(r) for r in spark.table(table).collect()],
            "rebuilding empty schemas discarded the existing annotation",
        )
    else:
        boto3 = pytest.importorskip("boto3")
        pytest.importorskip("requests")
        from cosmos_augmentation.generate import GeneratedVideo
        from cosmos_augmentation.ingest_results import CosmosResultIngester

        def upload(stream, bucket, key, **kwargs):
            destination = tmp_path / "objects" / key
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(stream.read())

        monkeypatch.setattr(
            boto3, "client", lambda *a, **kw: SimpleNamespace(upload_fileobj=upload)
        )
        cfg.cosmos = SimpleNamespace(
            namespace=cfg.nvidia.namespace_gold, output_s3_prefix="outputs"
        )
        writer = CosmosResultIngester(spark, cfg)
        for cid in ("clip-A", "clip-B"):
            video = GeneratedVideo(
                clip_id=cid,
                variation="fog",
                prompt="",
                model="fixture",
                seed=1,
                video_bytes=b"",
                generation_time_s=1.0,
            )
            if dataset == "generations-retry" and cid == "clip-B":
                from pyspark.sql import DataFrameWriterV2

                # Lose the lineage-table write after the metadata commit, then retry the batch.
                writer.write_metadata([video])

                def fail_lineage_commit(*args):
                    raise OSError(errno.EIO, "injected lineage commit failure")

                with monkeypatch.context() as patch:
                    for operation in ("append", "create", "createOrReplace"):
                        patch.setattr(DataFrameWriterV2, operation, fail_lineage_commit)
                    with pytest.raises(OSError, match="injected lineage commit"):
                        writer.write_lineage([video])
            writer.write_metadata([video])
            writer.write_lineage([video])
        ids = {}
        for name, col in (
            ("generated_scenes", "clip_id"),
            ("generation_lineage", "source_clip_id"),
        ):
            ids[name] = sorted(
                r[0]
                for r in spark.table(table_name(cfg, "gold", name))
                .select(col)
                .collect()
            )
        expect(
            all(set(v) == {"clip-A", "clip-B"} for v in ids.values()),
            f"generation history: {ids}",
        )


@pytest.mark.parametrize("gold_mode", ["view", "materialized"])
# Review finding: with Silver built as views (the default) the legacy Gold builder
# looked for radar inputs with SHOW TABLES, found none and skipped the fusion table
def test_legacy_gold_fusion_finds_silver_views(view_catalog, gold_mode):
    from nvidia_ingestion.build_gold import NvidiaGoldBuilder

    spark, cfg = view_catalog
    cfg.nvidia.gold_mode = gold_mode
    radar = {"radar_front": [("clip-a", 10, 1.0), ("clip-b", 20, 2.0)], "radar_rear": [("clip-a", 30, 3.0)]}
    for name, rows in radar.items():
        spark.createDataFrame(rows, "clip_id string, timestamp long, range double").writeTo(
            table_name(cfg, "bronze", name)).using("iceberg").create()
        spark.sql(f"CREATE VIEW {table_name(cfg, 'silver', name)} AS "
                  f"SELECT * FROM {table_name(cfg, 'bronze', name)}")
    spark.createDataFrame([("clip-a", 0.0), ("clip-a", 1.0), ("clip-b", 0.0)],
                          "clip_id string, x double").writeTo(
        table_name(cfg, "silver", "egomotion")).using("iceberg").create()
    listed = {r[1] for r in spark.sql(
        f"SHOW TABLES IN {cfg.spark_catalog_name}.{cfg.nvidia.namespace_silver}").collect()}
    assert listed == {"egomotion"}, "the fixture must reproduce a catalog whose SHOW TABLES omits views"

    spark.createDataFrame([(1,)], "a int").createOrReplaceTempView("radar_session_scratch")
    try:
        builder = NvidiaGoldBuilder(spark, cfg)
        expect(builder._silver_objects() == ["egomotion", "radar_front", "radar_rear"],
               f"Silver objects found: {builder._silver_objects()}")
        rows = builder.build_radar_ego_fusion()
    finally:
        spark.catalog.dropTempView("radar_session_scratch")
    fused = {(r.sensor_name, r.clip_id): r.ego_sample_count
             for r in spark.table(table_name(cfg, "gold", "radar_ego_fusion")).collect()}
    expect(rows == 3 and fused == {("front", "clip-a"): 2, ("front", "clip-b"): 1, ("rear", "clip-a"): 2},
           f"radar fusion over Silver views: {rows} rows, {fused}")
