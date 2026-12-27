import ast
import json
import os
import runpy
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from .contracts import LAKEHOUSE, expect, known_issue


@pytest.mark.parametrize("operation", ["auxiliary", "smoke", "minimal", "benchmark"])
# Audit regression C02
def test_cleanup_respects_externally_owned_files(config, monkeypatch, operation):
    spark = MagicMock()
    spark.table.return_value.count.return_value = 1
    spark.sql.return_value.collect.return_value = [
        SimpleNamespace(fp="input.parquet", file_path="input.parquet", clip_id="A")
    ]
    spark.read.parquet.return_value.columns = ["value"]
    if operation == "auxiliary":
        from nvidia_ingestion import aux_registration as aux

        monkeypatch.setattr(aux, "build_spark_session", lambda *a, **kw: spark)
        monkeypatch.setattr(aux, "create_namespaces", lambda *a: None)
        monkeypatch.setattr(aux.BronzeRegistrar, "_register", lambda *a: 1)
        monkeypatch.setattr(aux.BronzeRegistrar, "register_nfs_sensor", lambda *a: 1)
        aux.run_aux_registration(config=config)
        external = {"aux_data_collection", "aux_sensor_presence", "aux_egomotion"}
    elif operation == "smoke":
        from nvidia_ingestion import test_zerocopy as smoke

        monkeypatch.setattr(smoke, "NvidiaPipelineConfig", lambda: config)
        monkeypatch.setattr(smoke, "build_spark_session", lambda *a, **kw: spark)
        isdir = os.path.isdir
        monkeypatch.setattr(
            os.path,
            "isdir",
            lambda p: False if p == "/tmp/nvidia-fuse/test_radar" else isdir(p),
        )
        smoke.main()
        external = {"clip_index", "sensor_extrinsics", "radar_test"}
    elif operation == "minimal":
        sql = pytest.importorskip("pyspark.sql")
        builder = MagicMock()
        builder.appName.return_value = builder.config.return_value = builder
        builder.getOrCreate.return_value = spark
        monkeypatch.setattr(sql, "SparkSession", SimpleNamespace(builder=builder))
        monkeypatch.setenv("PYSPARK_SUBMIT_ARGS", "")
        runpy.run_path(str(LAKEHOUSE / "nvidia_ingestion/test_minimal.py"))
        external = {"cam_intrinsics"}
    else:
        pytest.importorskip("pyspark")
        from nvidia_ingestion import scalability_bench

        def result(query):
            rows = (
                [(None, "clip_index")]
                if query.startswith("SHOW TABLES") and query.endswith(".bronze")
                else []
            )
            return SimpleNamespace(collect=lambda: rows)

        spark.sql.side_effect = result
        scalability_bench.teardown(spark, "bronze", "silver", "gold")
        external = {"clip_index"}
    commands = [call.args[0].split() for call in spark.sql.call_args_list]
    purged = {
        words[-2].split(".")[-1]
        for words in commands
        if words[:2] == ["DROP", "TABLE"] and words[-1] == "PURGE"
    }
    expect(
        not (purged & external),
        f"purge requested for external tables {sorted(purged & external)}",
    )


@known_issue("M19")
def test_reachable_history_omits_literal_minio_client_pairs():
    root = LAKEHOUSE.parents[1]

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=root, stderr=subprocess.DEVNULL
        )

    if (
        not (root / ".git").exists()
        or git("rev-parse", "--is-shallow-repository").strip() == b"true"
    ):
        pytest.skip("requires the project's full local Git history")
    paths = [
        f"{prefix}/workspace_dir/{name}.py"
        for prefix in ("Lakehouse", "Lakehouse/DeltaLake")
        for name in (
            "storage_utils/minio_utils",
            "exp/acid",
            "exp/lake_uwb",
            "exp/exp_spark_builder",
            "lakehouse/spark_builder",
        )
    ]
    objects = git("rev-list", "--objects", "--all", "--", *paths).splitlines()
    hits = []
    for row in objects:
        oid, _, path = row.partition(b" ")
        if path.decode() not in paths:
            continue
        tree = ast.parse(git("cat-file", "blob", oid))
        variables = {
            t.id: n.value
            for n in tree.body
            if isinstance(n, ast.Assign)
            for t in n.targets
            if isinstance(t, ast.Name)
        }
        members = []
        for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
            if getattr(call.func, "id", None) == "Minio":
                members.extend((kw.arg, kw.value) for kw in call.keywords)
            if (
                getattr(call.func, "attr", None) == "config"
                and len(call.args) == 2
                and isinstance(call.args[0], ast.Constant)
            ):
                kinds = {
                    "spark.hadoop.fs.s3a.access.key": "access_key",
                    "spark.hadoop.fs.s3a.secret.key": "secret_key",
                }
                members.append((kinds.get(call.args[0].value), call.args[1]))
        locations = set()
        for kind, value in members:
            if isinstance(value, ast.Name):
                value = variables.get(value.id)
            if (
                kind in {"access_key", "secret_key"}
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and len(value.value) >= 16
            ):
                locations.add((kind, value.lineno))
        if {kind for kind, line in locations} == {"access_key", "secret_key"}:
            hits.append((path.decode(), sorted(locations)))
    # Keep Git blobs, AST constants and credential material out of failure messages.
    expect(not hits, f"literal MinIO credential pair in history at {sorted(hits)}")


@pytest.mark.parametrize("consumer", ["silver", "gold"])
# Audit regression M21
def test_pipeline_provides_required_inputs_at_consumer_entry(
    iceberg, tmp_path, monkeypatch, consumer
):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from nvidia_ingestion import (
        aux_registration,
        canonical_bronze,
        edge_case_scorer,
        pipeline,
        quality_checks,
        register_bronze,
    )

    spark, config = iceberg
    for path, fields in {
        "clip_index.parquet": {"chunk": [1]},
        "metadata/data_collection.parquet": {"country": ["KR"], "month": [1], "hour_of_day": [9]},
        "metadata/feature_presence.parquet": {"radar_front": [True]},
        "metadata/sensor_presence.parquet": {"radar_front": [True]},
        "labels/egomotion/chunk_0/clip-A.parquet": {"timestamp": [10]},
    }.items():
        dest = tmp_path / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table({"clip_id": ["clip-A"], **fields}), dest)
    session = spark.newSession()
    monkeypatch.setattr(session, "stop", lambda: None)
    for module in (register_bronze, canonical_bronze, aux_registration):
        monkeypatch.setattr(module, "build_spark_session", lambda *args, **kw: session)
    # Limit optional canonical outputs to the actual Clip builder for this tiny corpus.
    monkeypatch.setattr(
        canonical_bronze.CanonicalBronzeBuilder,
        "build_all",
        lambda self: {"Clip": self.build_clip()},
    )

    class ReachedConsumer(Exception):
        pass

    def first_consumer(**kwargs):
        namespace = f"{config.spark_catalog_name}.{config.nvidia.namespace_bronze}"
        tables = {
            r.tableName.lower()
            for r in spark.sql(f"SHOW TABLES IN {namespace}").collect()
        }
        assert "clip_index" in tables or "clip" in tables, (
            "the Bronze stage must have registered data"
        )
        required = {
            "clip",
            "aux_egomotion",
            "aux_sensor_presence",
        }
        if consumer == "gold":
            required.add("aux_data_collection")
        expect(
            required <= tables,
            f"unavailable at {consumer} entry: {sorted(required - tables)}",
        )
        raise ReachedConsumer()

    if consumer == "silver":
        monkeypatch.setattr(quality_checks, "run_quality_pipeline", first_consumer)
    else:
        # Probe Gold independently even when the preceding Silver check would stop the run.
        monkeypatch.setattr(
            quality_checks, "run_quality_pipeline", lambda **kw: (None, {})
        )
        monkeypatch.setattr(edge_case_scorer, "run_gold_scoring", first_consumer)
    with pytest.raises(ReachedConsumer):
        pipeline.run_pipeline({"bronze": True, "silver": True, "gold": True}, config)


def test_benchmark_results_of_earlier_runs_are_kept(tmp_path, monkeypatch, capsys):
    from nvidia_ingestion import benchmark

    path = tmp_path / "results.json"

    def run(name):
        tracker = benchmark.BenchmarkTracker(name, str(path))
        tracker.begin("bronze", "lidar")
        tracker.end(rows_out=1)
        tracker.flush()

    def stored():
        return [r["run_name"] for r in json.loads(path.read_text())]

    run("first")
    run("second")
    expect(stored() == ["first", "second"], f"{stored()}")

    # a file that was cut off still holds the results before the damage
    damaged = path.read_text()[:-20]
    path.write_text(damaged)
    run("third")
    aside = list(tmp_path.glob("results.json.unreadable-*"))
    expect([p.read_text() for p in aside] == [damaged] and str(aside[0]) in capsys.readouterr().out,
           f"the damaged file is gone: {sorted(p.name for p in tmp_path.iterdir())}")
    expect(stored() == ["third"], f"{stored()}")

    # the disk fills up while the results are written
    def full(results, handle, **options):
        handle.write("[{")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(benchmark.json, "dump", full)
    with pytest.raises(OSError):
        run("fourth")
    expect(stored() == ["third"], "the stored results are gone")
