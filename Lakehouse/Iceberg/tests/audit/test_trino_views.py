"""The Silver and Gold views carry their query for Trino as well as for Spark.

Spark stores the text of a view for itself only, and Trino refuses a view without a
text of its own, so the query layer of the stack could not read Silver or Gold. What
these tests cannot show is that Trino accepts the text: that takes a running Trino.
They pin the text, so that a change to it is a decision.
"""
import copy
import zipfile

import pytest

from .contracts import LAKEHOUSE, expect

SENSORS = ("Clip", "Calibration", "Camera", "Lidar", "Radar", "EgoMotion")
SCORE_COLUMNS = (
    "clip_id string, difficulty_score double, difficulty_camera double, difficulty_lidar double, "
    "scene_score double, perception_score double, backend string, detail string, scored_at string, "
    "sensor_covered boolean"
)
# A score that is one clip's own and the Gold threshold at the same time. Read as a
# plain number, Trino 479 turns it into 0.9585656337041516 (it divides two rounded
# values, DecimalConversions.shortDecimalToDouble) and would leave that clip out.
ON_THE_THRESHOLD = 0.9585656337041515
# 0.9740000418957325 was the threshold of the Gold views in the catalog of 2026-10.
AWKWARD = (ON_THE_THRESHOLD, 0.9740000418957325, 0.9461889159864163, 0.9600910497414965, 1e-05)


def full_name(cfg, layer, table):
    return f"{cfg.spark_catalog_name}.{getattr(cfg.nvidia, 'namespace_' + layer)}.{table}"


def _layers(spark, cfg):
    """Bronze for ten clips, a report that fails clip-9, and scores that put clip-7
    exactly on the threshold of the hardest 20 %."""
    for name in SENSORS:
        spark.createDataFrame([(f"clip-{i}", i) for i in range(10)], "clip_id string, n int").writeTo(
            full_name(cfg, "bronze", name)).using("iceberg").create()
    spark.createDataFrame(
        [("clip-9", "timestamps", "FAIL", None, None, "t"), ("*", "schema", "FAIL", None, None, "t"),
         ("clip-3", "camera", "WARN", None, None, "t")],
        "clip_id string, check_name string, status string, detail string, sensor string, checked_at string",
    ).writeTo(full_name(cfg, "silver", "quality_report")).using("iceberg").create()
    values = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, ON_THE_THRESHOLD, 0.98, 0.99]
    return spark.createDataFrame(
        [(f"clip-{i}", v, v, v, 0.0, None, "metadata", "{}", "t", True) for i, v in enumerate(values)],
        SCORE_COLUMNS,
    )


def _clips(spark, view):
    return sorted(r.clip_id for r in spark.table(view).collect())


def _properties(spark, view):
    return {r[0]: r[1] for r in spark.sql(f"SHOW TBLPROPERTIES {view}").collect()}


def test_one_query_is_written_for_each_engine():
    from nvidia_ingestion.trino_views import NotForTrino, SparkText, TrinoText

    def select(d):
        return (f"SELECT {d.column('snr (dB)')} FROM {d.table('iceberg.nvidia_gold.clip_scores')} "
                f"WHERE difficulty_camera >= {d.double(0.9740000418957325)}")

    trino = TrinoText("iceberg", "lake")
    expect(select(SparkText()) == "SELECT `snr (dB)` FROM iceberg.nvidia_gold.clip_scores "
           "WHERE difficulty_camera >= 0.9740000418957325", f"Spark text: {select(SparkText())}")
    expect(select(trino) == 'SELECT "snr (dB)" FROM "lake"."nvidia_gold"."clip_scores" '
           "WHERE difficulty_camera >= DOUBLE '0.9740000418957325'", f"Trino text: {select(trino)}")
    expect((SparkText().column("a`b"), trino.column('a"b')) == ("`a``b`", '"a""b"'),
           "a quote in the name of a column is doubled")
    expect(SparkText().double(None) == "NULL" and trino.double(None) == "NULL",
           "a run without eligible clips has no threshold: both texts compare with NULL")
    expect(trino.double(1e-05) == "DOUBLE '1e-05'" and trino.double(1) == "DOUBLE '1.0'",
           "a threshold is written as the double it is")
    expect(trino.table('iceberg.ns.odd"name') == '"lake"."ns"."odd""name"', "a quote in a name is doubled")
    for name, why in (("spark_catalog.ns.Camera", "another catalog"), ("iceberg.a.b.Camera", "two levels"),
                      ("Camera", "no catalog")):
        with pytest.raises(NotForTrino):
            trino.table(name)
            pytest.fail(f"{name} ({why}) got a Trino name")
    with pytest.raises(NotForTrino):
        trino.double(float("nan"))


def test_trino_catalog_name_follows_spark_unless_set(monkeypatch):
    from nvidia_ingestion.config import NvidiaPipelineConfig

    monkeypatch.delenv("TRINO_CATALOG_NAME", raising=False)
    monkeypatch.setenv("SPARK_CATALOG_NAME", "lakecat")
    cfg = NvidiaPipelineConfig()
    expect(cfg.trino_catalog == "lakecat", f"default: {cfg.trino_catalog!r}")
    cfg.spark_catalog_name = "renamed"
    expect(cfg.trino_catalog == "renamed", "the default does not follow the Spark name")
    for value, expected in (("iceberg", "iceberg"), ("", "lakecat"), ("off", ""), (" OFF ", "")):
        monkeypatch.setenv("TRINO_CATALOG_NAME", value)
        got = NvidiaPipelineConfig().trino_catalog
        expect(got == expected, f"TRINO_CATALOG_NAME={value!r} gives {got!r}, expected {expected!r}")


def test_the_stack_names_the_catalog_as_the_views_do(monkeypatch):
    """The Trino text of a view names the catalog. With the defaults that is the
    catalog file the stack ships, and the one the example environment names."""
    from nvidia_ingestion.config import NvidiaPipelineConfig

    for variable in ("TRINO_CATALOG_NAME", "SPARK_CATALOG_NAME"):
        monkeypatch.delenv(variable, raising=False)
    catalogs = LAKEHOUSE / "trino/etc/catalog"
    default = NvidiaPipelineConfig().trino_catalog
    expect((catalogs / f"{default}.properties").is_file(),
           f"views are written for the Trino catalog {default!r}, and trino/etc/catalog has no such file")
    example = dict(
        line.split("#")[0].strip().split("=", 1)
        for line in (LAKEHOUSE / ".env.example").read_text().splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )
    expect("TRINO_CATALOG_NAME" in example, ".env.example does not mention TRINO_CATALOG_NAME")
    expect((catalogs / f"{example['TRINO_CATALOG_NAME']}.properties").is_file(),
           f".env.example names the Trino catalog {example['TRINO_CATALOG_NAME']!r}, which the stack lacks")
    compose = (LAKEHOUSE / "docker-compose.yml").read_text()
    spark_service = compose.split("\n  spark-iceberg:")[1].split("\n  trino:")[0]
    expect("- TRINO_CATALOG_NAME\n" in spark_service,
           "the Spark container, which writes the views, is not given TRINO_CATALOG_NAME")


def test_spark_reads_a_plain_number_as_the_double_it_stands_for(local_spark):
    """Why the Spark text may keep the plain number, and the Trino text may not."""
    for value in AWKWARD:
        row = local_spark.sql(
            f"SELECT d >= {value!r} AS not_below, d <= {value!r} AS not_above "
            f"FROM (SELECT CAST('{value!r}' AS DOUBLE) AS d)"
        ).collect()[0]
        expect(row.not_below and row.not_above, f"Spark compares a double {value!r} with another number")


def test_silver_and_gold_views_carry_their_query_for_trino(view_catalog, capsys):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend
    from nvidia_ingestion.quality_checks import SILVER_VIEW_TABLES, SilverQualityBuilder
    from nvidia_ingestion.trino_views import DROP_DIALECT_ALLOWED, ViewWriter

    spark, cfg = view_catalog
    cfg.trino_catalog_name = "lake"         # Trino knows the catalog under a name of its own
    cat = cfg.spark_catalog_name
    bronze, silver, gold = (getattr(cfg.nvidia, "namespace_" + layer) for layer in ("bronze", "silver", "gold"))
    scores = _layers(spark, cfg)
    stored = ViewWriter(spark, cfg).dialects

    def build(top_pct):
        capsys.readouterr()
        SilverQualityBuilder(spark, cfg).build_silver_views()
        silver_out = capsys.readouterr().out
        results = EdgeCaseScorer(spark, cfg, MetadataBackend()).build_gold_subset(scores, top_pct=top_pct)
        return results, silver_out, capsys.readouterr().out

    def expect_texts(threshold, kept):
        failed = stored(f"{cat}.{silver}._failed_clips")
        expect(failed == {
            "spark": f"SELECT DISTINCT clip_id FROM {cat}.{silver}.quality_report "
                     "WHERE status = 'FAIL' AND clip_id != '*'",
            "trino": f'SELECT DISTINCT clip_id FROM "lake"."{silver}"."quality_report" '
                     "WHERE status = 'FAIL' AND clip_id != '*'",
        }, f"_failed_clips: {failed}")
        for name in SILVER_VIEW_TABLES:
            texts = stored(f"{cat}.{silver}.{name}")
            expect(texts == {
                "spark": f"SELECT `clip_id`, `n` FROM {cat}.{bronze}.{name} "
                         f"WHERE clip_id NOT IN (SELECT clip_id FROM {cat}.{silver}._failed_clips)",
                "trino": f'SELECT "clip_id", "n" FROM "lake"."{bronze}"."{name}" '
                         f'WHERE clip_id NOT IN (SELECT clip_id FROM "lake"."{silver}"."_failed_clips")',
            }, f"Silver {name}: {texts}")
            texts = stored(f"{cat}.{gold}.{name}")
            expect(texts == {
                "spark": f"SELECT s.`clip_id`, s.`n` FROM {cat}.{silver}.{name} s WHERE s.clip_id IN ("
                         f"  SELECT clip_id FROM {cat}.{gold}.clip_scores "
                         f"  WHERE difficulty_camera >= {threshold!r}   AND difficulty_camera >= 0 "
                         "  AND sensor_covered  OR gold_for_failure)",
                "trino": f'SELECT s."clip_id", s."n" FROM "lake"."{silver}"."{name}" s WHERE s.clip_id IN ('
                         f'  SELECT clip_id FROM "lake"."{gold}"."clip_scores" '
                         f"  WHERE difficulty_camera >= DOUBLE '{threshold!r}'   AND difficulty_camera >= 0 "
                         "  AND sensor_covered  OR gold_for_failure)",
            }, f"Gold {name}: {texts}")
            for layer in (silver, gold):
                expect(_properties(spark, f"{cat}.{layer}.{name}").get(DROP_DIALECT_ALLOWED) == "true",
                       f"{layer}.{name} would refuse the CREATE OR REPLACE VIEW of the next run")
            expect(_clips(spark, f"{cat}.{gold}.{name}") == kept, f"Gold {name} read by Spark: "
                   f"{_clips(spark, f'{cat}.{gold}.{name}')}")

    # the hardest 20 % of ten clips: the threshold is the score of clip-7, which stays in
    results, silver_out, gold_out = build(20.0)
    expect(results == {name: 2 for name in SILVER_VIEW_TABLES}, f"Gold views: {results}")
    expect_texts(ON_THE_THRESHOLD, ["clip-7", "clip-8"])
    expect("7 of 7 views carry their query for Trino as well (catalog name there: lake)" in silver_out
           and "6 of 6 views carry their query for Trino as well" in gold_out and "[WARN]" not in silver_out,
           f"what Trino can read is not reported:\n{silver_out}\n{gold_out}")

    # the next run meets views with two texts and must replace both of them
    results, _, _ = build(50.0)
    expect(results == {name: 5 for name in SILVER_VIEW_TABLES}, f"Gold views of the second run: {results}")
    expect_texts(0.4, ["clip-4", "clip-5", "clip-6", "clip-7", "clip-8"])


def _change_columns(spark, cfg, name):
    """A Bronze table of `_layers` again, with a column more and in another order."""
    spark.sql(f"SELECT n AS added, n + 100 AS n, clip_id FROM {full_name(cfg, 'bronze', name)}").writeTo(
        full_name(cfg, "bronze", name)).using("iceberg").createOrReplace()


# An Iceberg view runs its text again on every read and names the results by position. With
# SELECT * in the text, a Bronze table that was built with other columns showed their values
# under the old names. Trino refuses such a view.
def test_silver_and_gold_views_keep_their_columns_when_bronze_is_built_again(view_catalog):
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend
    from nvidia_ingestion.quality_checks import SilverQualityBuilder

    spark, cfg = view_catalog
    scores = _layers(spark, cfg)
    SilverQualityBuilder(spark, cfg).build_silver_views()
    EdgeCaseScorer(spark, cfg, MetadataBackend()).build_gold_subset(scores, top_pct=20.0)
    _change_columns(spark, cfg, "Camera")
    for layer, clips in (("silver", 9), ("gold", 2)):
        rows = [(r.clip_id, r.n) for r in spark.table(full_name(cfg, layer, "Camera")).collect()]
        expect(len(rows) == clips and all(r[1] == 100 + int(r[0].removeprefix("clip-")) for r in rows),
               f"{layer} shows other values under the names clip_id and n: {rows}")


def test_views_of_earlier_releases_that_no_longer_fit_are_named_and_not_used(view_catalog, capsys):
    from nvidia_ingestion.build_gold import NvidiaGoldBuilder
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, GoldViewError, MetadataBackend
    from nvidia_ingestion.quality_checks import SilverQualityBuilder
    from nvidia_ingestion.trino_views import warn_of_misnamed_views

    spark, cfg = view_catalog
    scores = _layers(spark, cfg)
    SilverQualityBuilder(spark, cfg).build_silver_views()
    views = {"Camera": "Camera", "radar_front": "Camera", "Clip": "Clip", "egomotion": "EgoMotion"}
    camera, sensor, clip, _ = (full_name(cfg, "silver", name) for name in views)
    for name, table in views.items():               # as an earlier release wrote them
        spark.sql(f"CREATE OR REPLACE VIEW {full_name(cfg, 'silver', name)} AS "
                  f"SELECT * FROM {full_name(cfg, 'bronze', table)}")
    cfg.nvidia.gold_mode = "view"
    spark.sql(f"CREATE VIEW {full_name(cfg, 'gold', 'own')} AS SELECT * FROM {camera}")

    def warned():
        capsys.readouterr()
        warn_of_misnamed_views(spark, cfg)
        return capsys.readouterr().out

    scorer, legacy = EdgeCaseScorer(spark, cfg, MetadataBackend()), NvidiaGoldBuilder(spark, cfg)
    expect(warned() == "" and scorer.build_gold_subset(scores)["Camera"] >= 0
           and legacy.build_radar_ego_fusion() == 10, "a view that fits its table is no reason for a warning")

    _change_columns(spark, cfg, "Camera")
    row = spark.table(camera).first()
    expect(str(row.clip_id).isdigit(), f"the premise: the old view shows the new column as clip_id: {row}")
    said = warned()
    expect(all(f"{view}: its column clip_id shows the values of added" in said for view in (camera, sensor))
           and clip not in said and "Build Silver again" in said,
           f"the two views with wrong names have to be named, and what to do: {said}")
    with pytest.raises(GoldViewError) as failure:
        scorer.build_gold_subset(scores)
    expect(failure.value.results["Camera"] == failure.value.results["radar_front"] == -1
           and failure.value.results["Clip"] >= 0, f"Gold views over Silver: {failure.value.results}")
    with pytest.raises(RuntimeError, match="shows the values of added.*Build Silver again"):
        legacy.build_radar_ego_fusion()
    expect(scorer._layer_table("Clip").count() == 10, "a view that fits is refused")
    with pytest.raises(RuntimeError, match="shows the values of added"):
        scorer._layer_table("Camera")

    # Gold views come after Silver; once Silver is right they are the ones to build again
    for view in (camera, sensor):
        spark.sql(f"CREATE OR REPLACE VIEW {view} AS SELECT added, n, clip_id "
                  f"FROM {full_name(cfg, 'bronze', 'Camera')}")
    said = warned()
    expect(full_name(cfg, "gold", "own") in said and "Build Gold again." in said and camera not in said,
           f"the view over the new Silver view shows wrong names, and the output says: {said}")


def test_a_silver_view_that_shows_ids_of_copied_files_as_clips_is_named_and_not_used(
        iceberg, view_catalog, tmp_path, capsys):
    """Registered files are named after their clip, and Silver takes the clip from there. A load
    that copies writes files of its own, named after nothing, and stores the clip in the table."""
    pa, pq = pytest.importorskip("pyarrow"), pytest.importorskip("pyarrow.parquet")
    from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester
    from nvidia_ingestion.register_bronze import BronzeRegistrar
    from nvidia_ingestion.transform_silver import _CLIP_ID_EXPR, NvidiaSilverTransformer
    from nvidia_ingestion.trino_views import CatalogViews, warn_of_misnamed_views

    # Only one of the two local catalogs has views, and only the other one reads registered files
    spark, cfg = view_catalog
    bronze = copy.deepcopy(cfg)
    bronze.spark_catalog_name = "audit"
    silver, table = NvidiaSilverTransformer(spark, cfg), full_name(bronze, "bronze", "egomotion")
    silver._bronze = lambda name: full_name(bronze, "bronze", name)
    view, older = (full_name(cfg, "silver", name) for name in ("egomotion", "older"))
    clip = "11111111-1111-1111-1111-111111111111"
    unpacked = tmp_path / f"labels/egomotion/egomotion.chunk_0000/{clip}.egomotion.parquet"
    unpacked.parent.mkdir(parents=True)

    def register(columns):
        pq.write_table(pa.table(columns), unpacked)
        assert BronzeRegistrar(spark, bronze).register_nfs_sensor("egomotion", "labels/egomotion") == 1

    def clips(of=view):
        return [r.clip_id for r in spark.table(of).collect()]

    def warned():
        capsys.readouterr()
        warn_of_misnamed_views(spark, cfg)
        return capsys.readouterr().out

    register({"timestamp": [0]})
    assert silver._transform_auto("egomotion") == 1
    spark.sql(f"CREATE VIEW {older} AS SELECT *, {_CLIP_ID_EXPR} AS clip_id FROM {table}")  # up to 2026-12
    expect(clips() == clips(older) == [clip] and not warned(), "the premise: both views show the clip")

    spark.sql(f"ALTER TABLE {table} ADD COLUMN clip_id string")
    expect(clips() == [clip] and not warned(), "the column of a load that was killed is empty, the view is right")
    with pytest.raises(RuntimeError, match="without a single value"):
        silver._transform_auto("egomotion")
        expect(False, f"Silver was built from an empty clip_id column and shows the clips {clips()}")

    register({"timestamp": [0], "clip_id": [clip]})
    expect(clips() == clips(older) == [clip] and not warned(),
           "files that store their clip and are named after it are no reason for a warning")

    with zipfile.ZipFile(tmp_path / "labels/egomotion/egomotion.chunk_0000.zip", "w") as archive:
        archive.write(unpacked, unpacked.name)
    assert NvidiaBronzeIngester(spark, bronze)._ingest_zipped_parquets("egomotion", "labels/egomotion") == 1
    expect(clips() != [clip] and clips(older) == [clip], f"the premise: {clips()}, {clips(older)}")
    said = warned()
    expect(f"{view}: its column clip_id shows ids from the names" in said and older not in said,
           f"the view with wrong clips has to be named, and only that one: {said}")
    with pytest.raises(RuntimeError, match="not named after clips.*Build Silver again"):
        CatalogViews(spark).rightly_named(view)
    assert silver._transform_auto("egomotion") == 1
    expect(clips() == [clip] and not warned(), "Silver was built again and is still wrong")


def test_the_statements_against_equal_names_leave_a_catalog_that_works(view_catalog, capsys):
    """Trino refuses lidar and Lidar. Without the Bronze table lidar, its Silver view is broken,
    and Gold scoring, which copies every view of Silver, fails from then on."""
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend
    from nvidia_ingestion.quality_checks import SILVER_VIEW_TABLES, SilverQualityBuilder
    from nvidia_ingestion.register_bronze import warn_of_name_clashes

    spark, cfg = view_catalog
    scores = _layers(spark, cfg)
    names = [full_name(cfg, layer, "lidar") for layer in ("bronze", "silver", "gold")]
    spark.sql(f"CREATE TABLE {names[0]} USING iceberg AS SELECT 'clip-8' AS clip_id")
    spark.sql(f"CREATE VIEW {names[1]} AS SELECT clip_id FROM {names[0]}")
    fusion, radar = (full_name(cfg, "gold", name) for name in ("lidar_with_ego", "radar_ego_fusion"))
    spark.sql(f"CREATE VIEW {fusion} AS SELECT clip_id FROM {names[1]}")        # nvidia_runner gold
    spark.sql(f"CREATE TABLE {radar} USING iceberg AS SELECT 'clip-8' AS clip_id")
    # The pipeline reads the raw tables from a namespace of its own, whose names are the same
    raw = copy.deepcopy(cfg)
    raw.nvidia.namespace_bronze += "_raw"
    spark.sql(f"CREATE NAMESPACE {cfg.spark_catalog_name}.{raw.nvidia.namespace_bronze}")
    spark.sql(f"CREATE TABLE {full_name(raw, 'bronze', 'lidar')} USING iceberg AS SELECT 'clip-8' AS clip_id")
    SilverQualityBuilder(spark, cfg).build_silver_views()
    scorer = EdgeCaseScorer(spark, cfg, MetadataBackend())
    expect("lidar" in scorer.build_gold_subset(scores), "the premise: Gold copies the raw view as well")

    def statements(config=cfg):
        capsys.readouterr()
        warn_of_name_clashes(spark, config)
        return [line.strip().removesuffix(";") for line in capsys.readouterr().out.splitlines()
                if line.strip().startswith("DROP ")]

    drops = statements()
    views = [f"DROP VIEW {fusion}", f"DROP VIEW {names[2]}", f"DROP VIEW {names[1]}"]
    expect(drops == [*views, f"DROP TABLE {names[0]}"], f"{drops}")
    expect(statements(raw) == views, f"a raw table of the pipeline is to be dropped: {statements(raw)}")
    for statement in drops:
        spark.sql(statement)
    results = scorer.build_gold_subset(scores)
    expect(set(results) == set(SILVER_VIEW_TABLES) and min(results.values()) >= 0 and not statements(),
           f"after the statements: {results}")


def test_a_run_of_an_older_version_can_still_replace_the_views(view_catalog):
    """A checkout from before this change writes a plain CREATE OR REPLACE VIEW. On a
    view with two texts Iceberg refuses that unless the view allows a dialect to go."""
    from nvidia_ingestion.quality_checks import SilverQualityBuilder
    from nvidia_ingestion.trino_views import ViewWriter

    spark, cfg = view_catalog
    _layers(spark, cfg)
    builder = SilverQualityBuilder(spark, cfg)
    builder.build_silver_views()
    camera = full_name(cfg, "silver", "Camera")
    stored = ViewWriter(spark, cfg).dialects
    expect(sorted(stored(camera)) == ["spark", "trino"], f"dialects after the build: {sorted(stored(camera))}")

    spark.sql(f"CREATE OR REPLACE VIEW {camera} AS SELECT * FROM {full_name(cfg, 'bronze', 'Camera')}")
    expect(sorted(stored(camera)) == ["spark"],
           "the replacement kept a Trino text that no longer says what the view selects")
    expect(len(_clips(spark, camera)) == 10, "the replacement is not what Spark reads")

    builder.build_silver_views()
    expect(sorted(stored(camera)) == ["spark", "trino"] and len(_clips(spark, camera)) == 9,
           "the next build did not restore the view for both engines")


def test_a_view_with_two_texts_is_still_known_as_the_builders_own(view_catalog, capsys):
    """A Gold view whose Silver source has gone keeps the threshold of the run that
    wrote it, so the next run drops it. The builder knows its own views by their Spark
    text, which a view with a Trino text and the property next to it must still show."""
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend
    from nvidia_ingestion.quality_checks import SILVER_VIEW_TABLES, SilverQualityBuilder
    from nvidia_ingestion.trino_views import ViewWriter

    spark, cfg = view_catalog
    scores = _layers(spark, cfg)
    SilverQualityBuilder(spark, cfg).build_silver_views()
    scorer = EdgeCaseScorer(spark, cfg, MetadataBackend())
    scorer.build_gold_subset(scores, top_pct=20.0)
    radar = full_name(cfg, "gold", "Radar")
    expect(sorted(ViewWriter(spark, cfg).dialects(radar)) == ["spark", "trino"],
           "the first run did not leave a view with two texts")

    spark.sql(f"DROP VIEW {full_name(cfg, 'silver', 'Radar')}")
    capsys.readouterr()
    results = scorer.build_gold_subset(scores, top_pct=50.0)
    out = capsys.readouterr().out
    expect(results == {name: 5 for name in SILVER_VIEW_TABLES if name != "Radar"}, f"Gold views: {results}")
    left = {r[1] for r in spark.sql(
        f"SHOW VIEWS IN {cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}").collect() if not r[2]}
    expect("Radar" not in left, f"Gold still has the view of the earlier run: {sorted(left)}")
    expect(out.count("[DROP]") == 1 and f"[DROP] {radar}" in out
           and f"difficulty_camera >= {ON_THE_THRESHOLD!r}" in out, f"the removed view is not reported:\n{out}")


def test_a_catalog_without_views_refuses_the_statement_as_it_always_has(iceberg):
    """The Hadoop catalog keeps no views at all. The statement fails there with the
    catalog's own error, as before, and no view is counted as written."""
    from nvidia_ingestion.trino_views import ViewWriter

    spark, cfg = iceberg
    table = full_name(cfg, "bronze", "Camera")
    spark.createDataFrame([("clip-0", 0)], "clip_id string, n int").writeTo(table).using("iceberg").create()
    writer = ViewWriter(spark, cfg)
    with pytest.raises(Exception) as refused:
        writer.create_or_replace(full_name(cfg, "silver", "Camera"), lambda d: f"SELECT * FROM {d.table(table)}")
    expect("not supported by catalog" in str(refused.value), f"not the catalog's own error: {refused.value}")
    expect(writer.written == [] and writer.spark_only == {}, "a view that was not created is counted")


def test_views_keep_only_their_spark_text_when_trino_is_switched_off(view_catalog, capsys):
    from nvidia_ingestion.quality_checks import SILVER_VIEW_TABLES, SilverQualityBuilder
    from nvidia_ingestion.trino_views import DROP_DIALECT_ALLOWED, ViewWriter

    spark, cfg = view_catalog
    cfg.trino_catalog_name = "off"
    _layers(spark, cfg)
    counts = SilverQualityBuilder(spark, cfg).build_silver_views()
    expect(counts == {name: 9 for name in SILVER_VIEW_TABLES}, f"Silver views: {counts}")
    for name in ("_failed_clips", *SILVER_VIEW_TABLES):
        view = full_name(cfg, "silver", name)
        expect(sorted(ViewWriter(spark, cfg).dialects(view)) == ["spark"], f"{name} has a Trino text")
        expect(DROP_DIALECT_ALLOWED not in _properties(spark, view), f"{name} was given the property")
    expect("TRINO_CATALOG_NAME is off" in capsys.readouterr().out, "the run does not say Trino is left out")


def test_a_view_trino_cannot_be_given_is_reported_and_is_not_an_error(view_catalog, monkeypatch, capsys):
    """Spark reads the view either way: the run goes on and names what Trino cannot read."""
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend
    from nvidia_ingestion.quality_checks import SILVER_VIEW_TABLES, SilverQualityBuilder
    from nvidia_ingestion.trino_views import ViewWriter

    spark, cfg = view_catalog
    scores = _layers(spark, cfg)
    SilverQualityBuilder(spark, cfg).build_silver_views()
    real = ViewWriter._add_text

    def failing(self, view, dialect, sql):
        if view.endswith(".Camera"):
            raise RuntimeError("catalog request timed out")
        return real(self, view, dialect, sql)

    monkeypatch.setattr(ViewWriter, "_add_text", failing)
    capsys.readouterr()
    results = EdgeCaseScorer(spark, cfg, MetadataBackend()).build_gold_subset(scores, top_pct=20.0)
    out = capsys.readouterr().out
    camera = full_name(cfg, "gold", "Camera")
    expect(results == {name: 2 for name in SILVER_VIEW_TABLES}, f"Gold views: {results}")
    expect(sorted(ViewWriter(spark, cfg).dialects(camera)) == ["spark"]
           and sorted(ViewWriter(spark, cfg).dialects(full_name(cfg, "gold", "Lidar"))) == ["spark", "trino"],
           "the failure of one view changed another, or left a text behind")
    expect(f"[WARN] {camera}: no query text for Trino (RuntimeError: catalog request timed out)" in out
           and f"5 of 6 views carry their query for Trino as well (catalog name there: {cfg.spark_catalog_name}); "
               f"Trino cannot read {camera}" in out, f"the view Trino cannot read is not named:\n{out}")


def test_spark_views_of_a_catalog_without_iceberg_views_are_written_as_before(spark_tables, monkeypatch, capsys):
    """The session catalog keeps Spark's own views: there is no second text to store,
    and the statement is the one the builder has always sent."""
    from nvidia_ingestion.quality_checks import SILVER_VIEW_TABLES, SilverQualityBuilder

    spark, cfg = spark_tables
    for name in SILVER_VIEW_TABLES:
        spark.sql(f"CREATE TABLE {full_name(cfg, 'bronze', name)} USING parquet AS "
                  "SELECT CAST(id AS STRING) clip_id FROM range(4)")
    spark.sql(f"CREATE TABLE {full_name(cfg, 'silver', 'quality_report')} USING parquet AS "
              "SELECT '3' clip_id, 'timestamps' check_name, 'FAIL' status")
    statements = []
    real_sql = spark.sql

    def recording(statement, *args, **kwargs):
        statements.append(statement)
        return real_sql(statement, *args, **kwargs)

    monkeypatch.setattr(spark, "sql", recording)
    counts = SilverQualityBuilder(spark, cfg).build_silver_views()
    expect(counts == {name: 3 for name in SILVER_VIEW_TABLES}, f"Silver views: {counts}")
    created = [s for s in statements if s.startswith("CREATE OR REPLACE VIEW")]
    expect(len(created) == 7 and not any("TBLPROPERTIES" in s for s in created),
           f"statements sent to a catalog without Iceberg views: {created}")
    out = capsys.readouterr().out
    expect(out.count("keeps no Iceberg views") == 1 and "0 of 7 views carry their query for Trino" in out,
           f"the run does not say, once, why Trino is left out:\n{out}")
