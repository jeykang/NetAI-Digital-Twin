import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from .contracts import LAKEHOUSE


@pytest.fixture
def evaluation(monkeypatch):
    # The evaluation programs import their sibling modules as top-level names.
    monkeypatch.syspath_prepend(str(LAKEHOUSE / "evaluation"))


@pytest.fixture(scope="session", autouse=True)
def input_checks(tmp_path_factory):
    """One place for the results of the input check (evaluation/check_inputs.py): every run asks for them, and most of the runs
    here are about the same clips and policies."""
    with pytest.MonkeyPatch.context() as env:
        env.setenv("EVAL_CHECKS", str(tmp_path_factory.mktemp("checks")))
        yield


@pytest.fixture(scope="session")
def local_spark(tmp_path_factory):
    sql = pytest.importorskip("pyspark.sql")
    from pyspark import java_gateway

    def start(command, preexec_fn=None, **how):
        # PySpark forks to start Java. If a test has used gRPC in this process before, gRPC can abort the child (seen with grpcio
        # 1.86.1), and every test with Spark fails. Python does not fork when it has nothing to call in the child. What PySpark
        # calls there keeps Ctrl-C away from Java, and so does a session of its own.
        return subprocess.Popen(command, start_new_session=True, **how)

    root = tmp_path_factory.mktemp("local-spark")
    jar = os.environ.get("ICEBERG_LOCAL_JAR")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("PYSPARK_PYTHON", sys.executable)
        env.setenv("SPARK_LOCAL_IP", "127.0.0.1")
        env.setattr(java_gateway, "Popen", start)
        env.chdir(root)
        builder = (
            sql.SparkSession.builder.master("local[1]")
            .appName("audit-regressions")
            .config("spark.ui.enabled", "false")
            .config("spark.ui.showConsoleProgress", "false")
            .config("spark.driver.host", "127.0.0.1")
            .config("spark.driver.bindAddress", "127.0.0.1")
            .config("spark.sql.shuffle.partitions", 1)
            .config("spark.sql.warehouse.dir", str(root / "warehouse"))
        )
        if jar:
            if not Path(jar).is_file():
                pytest.fail(
                    "ICEBERG_LOCAL_JAR must point to the local Iceberg Spark runtime"
                )
            builder = (
                builder.config("spark.jars", jar)
                .config(
                    "spark.sql.extensions",
                    "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
                )
                .config(
                    "spark.sql.catalog.audit", "org.apache.iceberg.spark.SparkCatalog"
                )
                .config("spark.sql.catalog.audit.type", "hadoop")
                .config("spark.sql.catalog.audit.warehouse", str(root / "iceberg"))
            )
        spark = builder.getOrCreate()
        spark.sparkContext.setLogLevel("OFF")
        try:
            yield spark
        finally:
            spark.stop()


@pytest.fixture
def config(tmp_path):
    from nvidia_ingestion.config import NvidiaPipelineConfig

    cfg = NvidiaPipelineConfig()
    cfg.nvidia.source_path = str(tmp_path)
    suffix = uuid4().hex[:12]
    cfg.nvidia.namespace_bronze = "bronze_" + suffix
    cfg.nvidia.namespace_silver = "silver_" + suffix
    cfg.nvidia.namespace_gold = "gold_" + suffix
    return cfg


@pytest.fixture
def catalogs(local_spark, config):
    """Create isolated, temporary namespaces in either actual local catalog."""

    def create(name):
        config.spark_catalog_name = name
        for ns in (
            config.nvidia.namespace_bronze,
            config.nvidia.namespace_silver,
            config.nvidia.namespace_gold,
        ):
            local_spark.sql(f"CREATE NAMESPACE {name}.{ns}")
        return local_spark, config

    return create


@pytest.fixture
def iceberg(catalogs):
    if not os.environ.get("ICEBERG_LOCAL_JAR"):
        pytest.skip("requires local Iceberg 1.8.1 runtime via ICEBERG_LOCAL_JAR")
    return catalogs("audit")


@pytest.fixture
def spark_tables(catalogs):
    return catalogs("spark_catalog")


@pytest.fixture
def view_catalog(local_spark, catalogs):
    """An Iceberg catalog that has views, like the REST catalog the stack uses: there
    SHOW TABLES lists tables only (the session catalog lists views as tables, and the
    Hadoop catalog `audit` has no views at all)."""
    if not os.environ.get("ICEBERG_LOCAL_JAR"):
        pytest.skip("requires local Iceberg 1.8.1 runtime via ICEBERG_LOCAL_JAR")
    local_spark.conf.set("spark.sql.catalog.viewcat", "org.apache.iceberg.spark.SparkCatalog")
    local_spark.conf.set("spark.sql.catalog.viewcat.catalog-impl",
                         "org.apache.iceberg.inmemory.InMemoryCatalog")
    # Its store fails for a task that has no row to write, and an adaptive plan of a MERGE into an
    # empty table has one.
    local_spark.conf.set("spark.sql.adaptive.enabled", "false")
    yield catalogs("viewcat")
    local_spark.conf.unset("spark.sql.adaptive.enabled")
