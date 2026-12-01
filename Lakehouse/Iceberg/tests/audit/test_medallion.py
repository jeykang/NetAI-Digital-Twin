import errno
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
    for name, fields in {
        "Clip": "'session_chunk_0001' session_id",
        "aux_sensor_presence": "true radar_front",
        "aux_egomotion": "1234 timestamp",
        "aux_data_collection": "0 hour_of_day",
    }.items():
        spark.sql(
            f"CREATE TABLE {table_name(cfg, 'bronze', name)} USING parquet AS "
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
        cfg.cosmos = SimpleNamespace(max_clips=0)
        ids = {rec.clip_id for rec in extract_clips(spark, cfg)}
        expect(ids == {a, b}, "augmentation replaced source UUIDs")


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
