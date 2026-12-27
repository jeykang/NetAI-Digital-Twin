"""Bronze tables from different sources (archives, FUSE mounts, S3), and what is built on them."""
import json
import os
import subprocess
import sys
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from .contracts import LAKEHOUSE, expect


def full_name(cfg, layer, table):
    return f"{cfg.spark_catalog_name}.{getattr(cfg.nvidia, 'namespace_' + layer)}.{table}"


class KeepRunning:
    """The shared Spark session, handed to a program that stops its session at the end."""

    def __init__(self, spark):
        self._spark = spark

    def __getattr__(self, name):
        return getattr(self._spark, name)

    def stop(self):
        pass


def run_benchmark(name, spark, cfg, monkeypatch, tmp_path, fuse_root):
    """main() of a benchmark program on the test catalog; returns (exit message, report)."""
    import importlib

    from nvidia_ingestion import config

    program = importlib.import_module(f"nvidia_ingestion.{name}")
    monkeypatch.setenv("SPARK_CATALOG_NAME", cfg.spark_catalog_name)
    for layer in ("bronze", "silver", "gold"):
        monkeypatch.setenv(f"NVIDIA_NS_{layer.upper()}", getattr(cfg.nvidia, f"namespace_{layer}"))
    monkeypatch.setattr(config, "build_spark_session", lambda *a, **kw: KeepRunning(spark))
    monkeypatch.setattr(program, "FUSE_ROOT", str(fuse_root))
    monkeypatch.setattr(program, "OUTPUT_PATH", str(tmp_path / "report.json"), raising=False)
    monkeypatch.setenv("BENCHMARK_OUTPUT", str(tmp_path / "report.json"))
    monkeypatch.setattr(program, "_time_query", lambda *a, **kw: (0.0, 0, [0.0]))
    message = None
    try:
        program.main()
    except SystemExit as exc:
        message = exc.code
    return message, json.loads((tmp_path / "report.json").read_text())


RADAR_VALUES = {"timestamp": 10, "range": 1.5, "snr (dB)": 7.0, "clip_id": "clip-a"}


@pytest.mark.parametrize("program", ["build_gold", "full_ingest", "quick_bench"])
@pytest.mark.parametrize("layouts", [
    {"radar_front": "timestamp long, range double, clip_id string",
     "radar_rear": "timestamp long, range double"},
    {"radar_front": "timestamp long, range double, `snr (dB)` double, clip_id string",
     "radar_rear": "range float, timestamp long"},
], ids=["other-order", "other-columns-and-types"])
# UNION ALL pairs columns by position. A radar table loaded by `nvidia_runner bronze` has a
# clip_id column of its own; a registered one gets it from its Silver view, behind sensor_name.
# With SELECT * for each sensor, Gold showed the sensor name as clip_id for one of the two,
# without an error.
def test_gold_radar_view_pairs_columns_by_name(view_catalog, monkeypatch, tmp_path, layouts, program):
    from nvidia_ingestion.build_gold import NvidiaGoldBuilder
    from nvidia_ingestion.transform_silver import NvidiaSilverTransformer

    spark, cfg = view_catalog
    silver = NvidiaSilverTransformer(spark, cfg)
    for name, layout in layouts.items():
        columns = spark.createDataFrame([], layout).columns
        spark.createDataFrame([tuple(RADAR_VALUES[c] for c in columns)], layout).writeTo(
            full_name(cfg, "bronze", name)).using("iceberg").create()
        silver._transform_radar(name)
    spark.createDataFrame([("clip-a", 0.0), ("clip-a", 1.0)], "clip_id string, x double").writeTo(
        full_name(cfg, "silver", "egomotion")).using("iceberg").create()

    if program == "build_gold":
        cfg.nvidia.gold_mode = "view"
        NvidiaGoldBuilder(spark, cfg).build_radar_ego_fusion()
    elif program == "full_ingest":
        from nvidia_ingestion import full_ingest

        monkeypatch.setattr(full_ingest, "CAT", cfg.spark_catalog_name)
        monkeypatch.setattr(full_ingest, "NS_SILVER", cfg.nvidia.namespace_silver)
        monkeypatch.setattr(full_ingest, "NS_GOLD", cfg.nvidia.namespace_gold)
        full_ingest.create_gold_views(spark, list(layouts))
    else:
        run_benchmark(program, spark, cfg, monkeypatch, tmp_path, tmp_path)
    gold = spark.table(full_name(cfg, "gold", "radar_ego_fusion"))
    counted = next(c for c in gold.columns if c.startswith("ego_"))
    columns = [c for c in gold.columns if c != counted]

    def rows(table, of=columns):
        return [{c: str(row.asDict().get(c)) for c in of} for row in table.collect()]

    wanted = [r for name in layouts for r in rows(spark.table(full_name(cfg, "silver", name)))]
    found = rows(gold)
    expect(sorted(found, key=str) == sorted(wanted, key=str),
           f"Gold must show each sensor's Silver values under their own names:\n{found}\nnot\n{wanted}")
    expect({r.sensor_name: r[counted] for r in gold.collect()} == {"front": 2, "rear": None},
           f"ego rows joined per sensor: {gold.collect()}")


def test_gold_view_keeps_its_columns_when_silver_is_rebuilt_in_another_order(view_catalog):
    # An Iceberg view runs its text again on every read and names the results by position, so
    # `SELECT l.*` returned the values of the new column order under the old names.
    from nvidia_ingestion.build_gold import NvidiaGoldBuilder

    spark, cfg = view_catalog
    cfg.nvidia.gold_mode = "view"
    spark.createDataFrame([("clip-a", 5, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)],
                          "clip_id string, timestamp long, x double, y double, z double, qw double, "
                          "qx double, qy double, qz double").writeTo(
        full_name(cfg, "silver", "egomotion")).using("iceberg").create()
    spark.createDataFrame([(1, "note-1", "clip-a")], "reference_timestamp long, note string, clip_id string").writeTo(
        full_name(cfg, "bronze", "lidar")).using("iceberg").create()
    lidar, bronze = full_name(cfg, "silver", "lidar"), full_name(cfg, "bronze", "lidar")
    spark.sql(f"CREATE VIEW {lidar} AS SELECT * FROM {bronze}")
    assert NvidiaGoldBuilder(spark, cfg).build_lidar_with_ego() == 1
    spark.sql(f"CREATE OR REPLACE VIEW {lidar} AS SELECT reference_timestamp, clip_id, note FROM {bronze}")
    row = spark.table(full_name(cfg, "gold", "lidar_with_ego")).first()
    expect((row.clip_id, row.note, row.ego_sample_count) == ("clip-a", "note-1", 1),
           f"after Silver was rebuilt in another column order the Gold view returns {row}")


@pytest.mark.parametrize("program", ["transform_silver", "full_ingest"])
# The same trap one layer below: with SELECT * a column that came behind the old ones was
# shown as clip_id, or as sensor_name.
def test_silver_views_keep_their_columns_when_bronze_is_registered_again(view_catalog, monkeypatch, program):
    from nvidia_ingestion import full_ingest
    from nvidia_ingestion.transform_silver import NvidiaSilverTransformer

    spark, cfg = view_catalog

    def register(layouts):
        for name, columns in layouts.items():
            spark.createDataFrame([tuple(columns)], ", ".join(f"`{c}` string" for c in columns)).writeTo(
                full_name(cfg, "bronze", name)).using("iceberg").createOrReplace()

    tables = {"lidar": ["note", "size (m)"], "egomotion": ["note", "size (m)", "clip_id"],
              "radar_front": ["note", "size (m)"], "radar_rear": ["note", "size (m)", "clip_id"]}
    register(tables)
    if program == "transform_silver":
        NvidiaSilverTransformer(spark, cfg).transform_all()
    else:
        monkeypatch.setattr(full_ingest, "CAT", cfg.spark_catalog_name)
        monkeypatch.setattr(full_ingest, "NS_BRONZE", cfg.nvidia.namespace_bronze)
        monkeypatch.setattr(full_ingest, "NS_SILVER", cfg.nvidia.namespace_silver)
        full_ingest.create_silver_views(spark, list(tables))
    register({name: ["new", *reversed(columns), "newer"] for name, columns in tables.items()})
    for name, columns in tables.items():
        row = spark.table(full_name(cfg, "silver", name)).first().asDict()
        wanted = {c: c for c in columns}            # every value is the name of its column
        if name.startswith("radar_") and program == "transform_silver":
            wanted["sensor_name"] = name.removeprefix("radar_")
        found = {c: row.get(c) for c in wanted}
        expect(found == wanted and row["clip_id"] not in ("note", "size (m)", "new", "newer"),
               f"{name} was registered with other columns, its Silver view returns {row}")


def catalog_of_full_ingest(monkeypatch, cfg):
    from nvidia_ingestion import full_ingest

    for name, value in {"CAT": cfg.spark_catalog_name, "NS_BRONZE": cfg.nvidia.namespace_bronze,
                        "NS_SILVER": cfg.nvidia.namespace_silver, "NS_GOLD": cfg.nvidia.namespace_gold}.items():
        monkeypatch.setattr(full_ingest, name, value)
    return full_ingest


@pytest.mark.parametrize("program", ["transform_silver", "full_ingest"])
# A copying load adds the column clip_id first and fills it with its last step. When it was
# killed in between, Silver took the empty column for the clips, and Gold joined nothing
def test_silver_is_not_built_from_an_empty_clip_id_column(view_catalog, monkeypatch, program):
    from nvidia_ingestion.transform_silver import NvidiaSilverTransformer

    spark, cfg = view_catalog
    for name, rows in {"cam_front_blur": [], "lidar": [(1, "clip-a"), (2, None)], "egomotion": [(1, None)]}.items():
        spark.sql(f"CREATE TABLE {full_name(cfg, 'bronze', name)} (timestamp bigint, clip_id string) USING iceberg")
        if rows:
            spark.createDataFrame(rows, "timestamp long, clip_id string").writeTo(
                full_name(cfg, "bronze", name)).append()
    if program == "transform_silver":
        found = NvidiaSilverTransformer(spark, cfg).transform_all()
        found = {name: rows for name, rows in found.items() if rows or name == "cam_front_blur"}
        expect(found == {"cam_front_blur": 0, "lidar": 2, "egomotion": -1}, f"Silver from an empty column: {found}")
        return
    full_ingest = catalog_of_full_ingest(monkeypatch, cfg)
    full_ingest.create_silver_views(spark, ["cam_front_blur", "lidar"])
    with pytest.raises(RuntimeError, match="egomotion has a clip_id column without a single value"):
        full_ingest.create_silver_views(spark, ["egomotion"])
        expect(False, f"Silver shows {spark.table(full_name(cfg, 'silver', 'egomotion')).collect()}")


def test_full_ingest_leaves_the_views_of_the_pipeline_alone(view_catalog, monkeypatch, tmp_path):
    # With --skip-register it took every table in Bronze, and replaced the Silver views of the
    # pipeline by views that also show the clips which failed the quality checks
    from nvidia_ingestion.quality_checks import SILVER_VIEW_TABLES, SilverQualityBuilder

    spark, cfg = view_catalog
    for name in (*SILVER_VIEW_TABLES, "Frame", "lidar", "clip_index"):
        spark.createDataFrame([("clip-a",), ("clip-b",)], "clip_id string").writeTo(
            full_name(cfg, "bronze", name)).using("iceberg").create()
    spark.createDataFrame([("clip-b", "schema", "FAIL")], "clip_id string, check_name string, status string").writeTo(
        full_name(cfg, "silver", "quality_report")).using("iceberg").create()
    SilverQualityBuilder(spark, cfg).build_silver_views()
    full_ingest = catalog_of_full_ingest(monkeypatch, cfg)
    monkeypatch.setattr(full_ingest, "build_spark", lambda: KeepRunning(spark))
    monkeypatch.setattr(full_ingest, "BENCHMARK_FILE", str(tmp_path / "report.json"))
    monkeypatch.setattr(full_ingest, "NFS_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["full_ingest", "--skip-fuse", "--skip-register"])
    full_ingest.main()
    silver = f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_silver}"
    clips = {view.viewName: sorted(r.clip_id for r in spark.table(f"{silver}.{view.viewName}").collect())
             for view in spark.sql(f"SHOW VIEWS IN {silver}").collect()}
    raw = {name: clips.pop(name, None) for name in ("lidar", "clip_index")}
    failed = clips.pop("_failed_clips", None)
    expect(raw == {"lidar": ["clip-a", "clip-b"], "clip_index": ["clip-a", "clip-b"]} and failed == ["clip-b"]
           and clips == dict.fromkeys(SILVER_VIEW_TABLES, ["clip-a"]),
           f"clip-b failed a quality check, and Silver shows {clips} of the pipeline and {raw}")


def test_silver_tells_a_missing_table_from_a_failed_view(view_catalog):
    from nvidia_ingestion.transform_silver import NvidiaSilverTransformer

    spark, cfg = view_catalog
    silver = NvidiaSilverTransformer(spark, cfg)
    spark.createDataFrame([("clip-a",)], "clip_id string").writeTo(
        full_name(cfg, "bronze", "Clip")).using("iceberg").create()
    with pytest.raises(RuntimeError, match="fill Bronze first"):
        silver.transform_all()
    there = {"clip_index", "egomotion", "radar_front", "cam_front_ts"}
    for name in there:
        spark.createDataFrame([("clip-a",)], "clip_id string").writeTo(
            full_name(cfg, "bronze", name)).using("iceberg").create()
    found = silver.transform_all()
    expect({t for t, rows in found.items() if rows == 1} == there and min(found.values()) == 0,
           f"a dataset without some of the files is not a failure: {found}")
    silver.spark = FailsOn(spark, "egomotion")
    found = silver.transform_all()
    expect([t for t, rows in found.items() if rows < 0] == ["egomotion"], f"egomotion cannot be read: {found}")


def test_silver_and_gold_programs_end_with_the_failure_of_a_table(view_catalog, monkeypatch):
    import runpy

    from nvidia_ingestion import benchmark, config

    spark, cfg = view_catalog
    for name, layout in {
        "clip_index": "clip_id string, split string", "data_collection": "clip_id string, month long",
        # release 26.03 has column names with a dot
        "sensor_presence": "clip_id string, `egomotion.offline` boolean",
        "vehicle_dimensions": "clip_id string, width double",
        "lidar": "clip_id string, reference_timestamp long",
        "egomotion": "clip_id string, timestamp long, x double, y double, z double, qw double, qx double, "
                     "qy double, qz double",
    }.items():
        columns = spark.createDataFrame([], layout).columns
        spark.createDataFrame([("clip-a",) + (None,) * (len(columns) - 1)], layout).writeTo(
            full_name(cfg, "bronze", name)).using("iceberg").create()
    monkeypatch.setenv("SPARK_CATALOG_NAME", cfg.spark_catalog_name)
    monkeypatch.setattr(benchmark.BenchmarkTracker, "flush", lambda self: None)
    for layer in ("bronze", "silver", "gold"):
        monkeypatch.setenv(f"NVIDIA_NS_{layer.upper()}", getattr(cfg.nvidia, f"namespace_{layer}"))

    def status(program, session):
        monkeypatch.setattr(config, "build_spark_session", lambda *a, **kw: KeepRunning(session))
        monkeypatch.delitem(sys.modules, f"nvidia_ingestion.{program}", raising=False)
        try:
            runpy.run_module(f"nvidia_ingestion.{program}", run_name="__main__")
        except SystemExit as exc:
            return exc.code
        return 0

    for program in ("transform_silver", "build_gold"):
        expect(not status(program, spark), f"{program} read every table and ends as if it had failed")
        expect(status(program, FailsOn(spark, "egomotion")), f"{program} could not read egomotion and ends with 0")
    # Gold without lidar is a failure while Bronze has it, and none for a dataset that lacks it
    with monkeypatch.context() as patch:
        patch.setenv("NVIDIA_LIDAR_MODE", "decoded")
        expect(status("build_gold", spark), "lidar_decoded does not exist, lidar does, and build_gold ends with 0")
    spark.sql(f"DROP VIEW {full_name(cfg, 'silver', 'lidar')}")
    expect(status("build_gold", spark), "Silver lacks the lidar that Bronze has, and build_gold ends with 0")
    spark.sql(f"DROP TABLE {full_name(cfg, 'bronze', 'lidar')}")
    expect(not status("build_gold", spark), "there is no lidar, and build_gold ends as if it had failed")


@pytest.mark.parametrize("error,goes_on", [
    ("RESTException: Service unavailable", False),
    ("Catalog lakehouse does not support views.", True),
    ("NoSuchNamespaceException: Namespace does not exist: silver", True)])
def test_gold_is_not_built_from_half_a_listing(config, error, goes_on):
    # The Silver sensors are views. If they cannot be listed, the Gold fusion would be written
    # without them, or not at all, and the run would look complete.
    pytest.importorskip("pyspark")
    from nvidia_ingestion.build_gold import NvidiaGoldBuilder

    def sql(statement):
        if statement.startswith("SHOW VIEWS"):
            raise RuntimeError(error)
        return SimpleNamespace(collect=lambda: [("silver", "egomotion", False)])

    builder = NvidiaGoldBuilder(SimpleNamespace(sql=sql), config)
    if goes_on:
        assert builder._silver_objects() == ["egomotion"]
        return
    with pytest.raises(RuntimeError, match="Service unavailable"):
        found = builder._silver_objects()
        expect(False, f"the views could not be listed, and Gold goes on with {found}")


@pytest.fixture
def started(tmp_path):
    """Start a program of nvidia_ingestion in a process of its own, where Spark and Arrow are
    stand-ins: opening a Spark session ends the process with "Spark session requested"."""
    stubs = tmp_path / "stubs"
    for path, text in {
        "pyspark/__init__.py": "",
        "pyspark/sql/__init__.py":
            "class _Builder:\n"
            "    def __getattr__(self, name):\n"
            "        raise SystemExit('Spark session requested')\n"
            "class SparkSession:\n"
            "    builder = _Builder()\n"
            "DataFrame = object\n",
        "pyspark/sql/functions.py": "def __getattr__(name):\n    return None\n",
        "pyarrow/__init__.py": "",
        "pyarrow/parquet.py": "",
    }.items():
        (stubs / path).parent.mkdir(parents=True, exist_ok=True)
        (stubs / path).write_text(text)

    def start(name, *args, form="file", fuse_root=tmp_path / "nothing-mounted"):
        module = [str(LAKEHOUSE / f"nvidia_ingestion/{name}.py")] if form == "file" else [
            "-m", f"nvidia_ingestion.{name}"]
        env = {**os.environ, "PYTHONPATH": str(stubs), "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("NVIDIA_FUSE_ROOT", None)
        if fuse_root is not None:
            env["NVIDIA_FUSE_ROOT"] = str(fuse_root)
        return subprocess.run([sys.executable, *module, *args], env=env, text=True, capture_output=True,
                              timeout=60, cwd=tmp_path if form == "file" else LAKEHOUSE)

    return start


@pytest.mark.parametrize("form", ["file", "module"])
@pytest.mark.parametrize("name", ["full_ingest", "full_benchmark", "continue_benchmark",
                                  "quick_bench", "fast_finish"])
# Started as a file, a program has only its own folder on the import path, not the package.
# `python nvidia_ingestion/full_ingest.py` is the start that its description documents.
def test_ingest_programs_start_as_file_and_as_module(started, tmp_path, name, form):
    (tmp_path / "fuse/radar/radar_front/radar_front.chunk_0000.zip").mkdir(parents=True)
    options = ["--help"] if name == "full_ingest" else []
    run = started(name, *options, form=form, fuse_root=tmp_path / "fuse")
    reached = run.returncode == 0 if options else "Spark session requested" in run.stderr
    expect(reached, f"started as a {form}, {name} ended with status {run.returncode}: {run.stderr[-600:]}")


@pytest.mark.parametrize("setting", [None, ""], ids=["unset", "empty"])
def test_full_ingest_mounts_where_the_mount_tool_does(started, setting):
    # Compose and the chart hand a variable that nobody set to the container with an empty value.
    run = started("full_ingest", form="module", fuse_root=setting)
    root = [line.split(":", 1)[1].strip() for line in run.stdout.splitlines() if "FUSE root:" in line]
    expect(root == ["/mnt/nvidia-fuse"], f"archives would be mounted under {root}: {run.stderr[-600:]}")


@pytest.mark.parametrize("name", ["full_benchmark", "continue_benchmark"])
# A benchmark that looks in a folder where nothing is mounted must not end as if it had
# registered the sensors.
def test_registering_benchmarks_stop_when_nothing_is_mounted(started, tmp_path, name):
    run = started(name, form="module")
    expect(run.returncode != 0 and "no mounted sensor archives" in run.stderr
           and str(tmp_path / "nothing-mounted") in run.stderr,
           f"status {run.returncode} without a mounted archive: {run.stderr[-600:]}")


@pytest.mark.parametrize("name", ["quick_bench", "fast_finish"])
def test_query_benchmarks_fail_when_the_raw_files_are_missing(view_catalog, monkeypatch, tmp_path, name):
    spark, cfg = view_catalog
    spark.createDataFrame([("clip-a", 5)], "clip_id string, timestamp long").writeTo(
        full_name(cfg, "bronze", "egomotion")).using("iceberg").create()
    message, report = run_benchmark(name, spark, cfg, monkeypatch, tmp_path, tmp_path / "nothing-mounted")
    expect(message and str(tmp_path / "nothing-mounted") in str(message) and report["query_benchmarks"],
           f"{name} measured no raw files; exit: {message!r}, report: {report['query_benchmarks']}")


def small_dataset(root, extracted=False):
    """One clip of every kind of file, in the folders of a mounted dataset."""
    def chunk(sensor):
        return root / sensor / (sensor.split("/")[-1] + ".chunk_0000" + ".zip" * (not extracted))

    pose = {c: [0.0] for c in ("timestamp", "x", "y", "z", "qw", "qx", "qy", "qz")}
    for path, columns in {
        chunk("labels/egomotion") / f"{CLIPS[0]}.egomotion.parquet": pose,
        chunk("lidar/lidar_top_360fov") / f"{CLIPS[0]}.lidar_top_360fov.parquet": {"reference_timestamp": [1]},
        chunk("radar/radar_front") / f"{CLIPS[0]}.radar_front.parquet": {"timestamp": [1], "distance": [2.0]},
        chunk("camera/camera_front") / f"{CLIPS[0]}.camera_front.timestamps.parquet": {"timestamp": [1]},
        root / "clip_index.parquet": {"clip_id": CLIPS[:1], "split": ["train"]},
        root / "metadata/data_collection.parquet": {"clip_id": CLIPS[:1], "month": [1]},
        root / "metadata/sensor_presence.parquet": {"clip_id": CLIPS[:1], "lidar": [1]},
        root / "calibration/vehicle_dimensions/v.chunk_0000.parquet": {"clip_id": CLIPS[:1], "width": [2.0]},
    }.items():
        write_parquet(path, columns)


@pytest.mark.parametrize("name", ["full_benchmark", "continue_benchmark", "fast_finish", "quick_bench"])
def test_benchmarks_end_with_the_failure_of_a_table(view_catalog, monkeypatch, tmp_path, capsys, name):
    from nvidia_ingestion.register_bronze import BronzeRegistrar
    from nvidia_ingestion.transform_silver import NvidiaSilverTransformer

    def copy_files(self, table, source, remaining=()):
        paths = [p for batch in [source, *remaining] for p in ([batch] if isinstance(batch, str) else batch)]
        spark.read.parquet(*paths).writeTo(self._full(table)).using("iceberg").createOrReplace()
        return spark.table(self._full(table)).count()

    spark, cfg = view_catalog
    monkeypatch.setattr(BronzeRegistrar, "_register", copy_files)       # this catalog reads no files
    monkeypatch.setenv("NVIDIA_SOURCE_PATH", str(tmp_path / "data"))
    cfg.nvidia.source_path = str(tmp_path / "data")
    small_dataset(tmp_path / "data", extracted=name == "fast_finish")
    if name != "full_benchmark":
        BronzeRegistrar(spark, cfg).register_all_fuse(str(tmp_path / "data"))
        NvidiaSilverTransformer(spark, cfg).transform_all()

    def run(session):
        capsys.readouterr()
        message, report = run_benchmark(name, session, cfg, monkeypatch, tmp_path, tmp_path / "data")
        raw = [q for q in report["query_benchmarks"] if q["tier"] == "raw"]
        expect(raw, f"{name} did not measure the raw files")
        return message, capsys.readouterr().out

    message, said = run(spark)
    expect(message is None, f"every table was built, and {name} ends with {message!r}")
    if name in ("full_benchmark", "continue_benchmark"):
        # the Gold tables of this small dataset are larger than a fifth of it
        gold = f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}"
        kinds = {r[1] for r in spark.sql(f"SHOW TABLES IN {gold}").collect()}
        expect({"lidar_with_ego", "radar_ego_fusion"} <= kinds, f"Gold lost a table: {kinds}")
        if name == "full_benchmark":
            expect(f"DROP TABLE {gold}.radar_ego_fusion;" in said and "PURGE" not in said,
                   "nothing says how to have views instead")
    message, _ = run(FailsOn(spark, "lidar"))
    expect(message and "lidar_with_ego" in message,
           f"{name} could not build lidar_with_ego and ends with {message!r}")
    if name != "quick_bench":
        return
    # An earlier release wrote SELECT * into the Silver views: a new column moves the others
    egomotion = full_name(cfg, "silver", "egomotion")
    spark.sql(f"CREATE OR REPLACE VIEW {egomotion} AS SELECT *, 'clip-a' AS clip_id "
              f"FROM {full_name(cfg, 'bronze', 'egomotion')}")
    spark.sql(f"ALTER TABLE {full_name(cfg, 'bronze', 'egomotion')} ADD COLUMN note string")
    message, said = run(spark)
    expect(message and "lidar_with_ego, radar_ego_fusion" in message and "Build Silver again" in said,
           f"the Silver view shows note as clip_id, and {name} ends with {message!r}")
    NvidiaSilverTransformer(spark, cfg).transform_all()
    for sensor in ("lidar", "radar_radar_front"):       # a dataset need not have every sensor
        spark.sql(f"DROP VIEW {full_name(cfg, 'silver', sensor)}")
        spark.sql(f"DROP TABLE {full_name(cfg, 'bronze', sensor)}")
        message, said = run(spark)
        expect(message is None, f"there is no {sensor}, and {name} ends with {message!r}")


def test_full_ingest_reports_sensors_without_data(monkeypatch, tmp_path):
    pytest.importorskip("pyspark")
    from nvidia_ingestion import full_ingest

    monkeypatch.setattr(full_ingest, "NFS_ROOT", str(tmp_path / "not-there"))
    monkeypatch.setattr(sys, "argv", ["full_ingest"])
    monkeypatch.setattr(full_ingest, "build_spark", lambda: pytest.fail("nothing to ingest, no need for Spark"))
    with pytest.raises(SystemExit, match="not-there"):
        full_ingest.main()


def test_full_ingest_mounts_each_sensor_where_the_others_look_for_it(monkeypatch, tmp_path):
    # fuse_mount puts labels/egomotion at <root>/labels/egomotion, and register_bronze and the
    # benchmarks read it there.
    pytest.importorskip("pyspark")
    from nvidia_ingestion import full_ingest

    sensors = ["labels/egomotion", "lidar/lidar_top_360fov", "radar/radar_front", "camera/camera_front"]
    for sensor in sensors:
        (tmp_path / "data" / sensor).mkdir(parents=True)
    places = {}
    for name, value in {
        "NFS_ROOT": str(tmp_path / "data"), "FUSE_ROOT": str(tmp_path / "fuse"), "build_spark": MagicMock,
        "mount_recursive": lambda folder, place, tool: places.update({folder: place}) or True,
        "mounted_sensor_files": lambda *a: [], "register_selected": lambda *a: 1,
        "create_silver_views": lambda *a: pytest.exit("mounted and registered"),
    }.items():
        monkeypatch.setattr(full_ingest, name, value)
    monkeypatch.setattr(full_ingest.os.path, "ismount", lambda path: path in places.values())
    monkeypatch.setattr(sys, "argv", ["full_ingest"])
    with pytest.raises(pytest.exit.Exception, match="mounted and registered"):
        full_ingest.main()
    wanted = {str(tmp_path / "data" / sensor): str(tmp_path / "fuse" / sensor) for sensor in sensors}
    expect(places == wanted, f"mounted at {places}")


def test_full_ingest_signs_in_with_the_passwords_of_the_installation(monkeypatch):
    pytest.importorskip("pyspark")
    from nvidia_ingestion import full_ingest

    options = {}

    class Builder:
        def appName(self, name):
            return self

        def config(self, key, value):
            options[key] = value
            return self

        def getOrCreate(self):
            return options

    monkeypatch.setattr(full_ingest, "SparkSession", SimpleNamespace(builder=Builder()))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "own-user")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "own-key")
    monkeypatch.setenv("POLARIS_CREDENTIAL", "root:own")
    full_ingest.build_spark()
    catalog, files = "spark.sql.catalog.iceberg.", "spark.hadoop.fs.s3a."
    wanted = {catalog + "s3.access-key-id": "own-user", catalog + "s3.secret-access-key": "own-key",
              files + "access.key": "own-user", files + "secret.key": "own-key",
              catalog + "credential": "root:own", catalog + "oauth2.credential": "root:own"}
    found = {key: options.get(key) for key in wanted}
    expect(found == wanted, f"signs in with {found}")


CLIPS = [f"{n}" * 8 + f"-{n * 4}-{n * 4}-{n * 4}-" + f"{n}" * 12 for n in "123"]


def write_parquet(path, columns):
    pa, pq = pytest.importorskip("pyarrow"), pytest.importorskip("pyarrow.parquet")
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(columns), path)


class FailsOn:
    """A Spark session whose catalog cannot open one of the tables."""

    def __init__(self, spark, table):
        self._spark, self._table = spark, table

    def __getattr__(self, name):
        return getattr(self._spark, name)

    def table(self, name):
        if name.endswith("." + self._table):
            raise RuntimeError("RESTException: Service unavailable")
        return self._spark.table(name)


@pytest.mark.parametrize("canonical,broken", [
    ("Camera", "cam_camera_rear_tele_30fov_ts"), ("Radar", "radar_radar_front_center_srr_0"),
    ("Frame", "cam_camera_rear_tele_30fov_ts"), ("Frame", "radar_radar_front_center_srr_0")])
# A raw table that cannot be opened is not a sensor that was never registered: without the
# difference, one failed catalog request gives a table that looks complete and lacks a sensor.
def test_canonical_build_leaves_out_only_sensors_that_were_never_registered(
        iceberg, tmp_path, canonical, broken):
    from nvidia_ingestion.canonical_bronze import CanonicalBronzeBuilder
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    spark, cfg = iceberg
    registrar = BronzeRegistrar(spark, cfg)
    tables = {"egomotion": ("labels/egomotion", {"timestamp": [0]}),
              "lidar": ("lidar/lidar_top_360fov", {"spin_start_timestamp": [1]})}
    for i, sensor in enumerate(("camera_front_wide_120fov", "camera_rear_tele_30fov")):
        tables[f"cam_{sensor}_ts"] = f"camera/{sensor}", {"timestamp": [2 + i]}
    for i, sensor in enumerate(("radar_front_center_mrr_2", "radar_front_center_srr_0")):
        tables[f"radar_{sensor}"] = f"radar/{sensor}", {"timestamp": [4 + i], "sensor_timestamp": [4 + i]}
    for table, (folder, columns) in tables.items():
        write_parquet(tmp_path / folder / "x.chunk_0000" / f"{CLIPS[0]}.x.parquet", columns)
        assert registrar.register_nfs_sensor(table, folder) == 1
    spark.createDataFrame([(CLIPS[0], 0)], "clip_id string, chunk long").writeTo(
        full_name(cfg, "bronze", "clip_index")).using("iceberg").create()

    def build(session):
        return getattr(CanonicalBronzeBuilder(session, cfg), f"build_{canonical.lower()}")()

    complete = build(spark)
    expect(complete == {"Camera": 2, "Radar": 2, "Frame": 6}[canonical],
           f"{canonical} without the sensors that do not exist: {complete} rows")
    with pytest.raises(RuntimeError, match="Service unavailable"):
        found = build(FailsOn(spark, broken))
        expect(False, f"{canonical} was written with {found} of {complete} rows")
    stored = spark.table(full_name(cfg, "bronze", canonical)).count()
    expect(stored == complete, f"{canonical} held {complete} rows and holds {stored} after the failure")


def test_obstacle_labels_of_an_unfinished_extraction_are_not_read(iceberg, tmp_path):
    from nvidia_ingestion.canonical_bronze import CanonicalBronzeBuilder

    spark, cfg = iceberg
    labels = tmp_path / "labels/obstacle.offline"
    row = {c: [0.0] for c in ("center_x", "center_y", "center_z", "size_x", "size_y", "size_z",
                              "orientation_x", "orientation_y", "orientation_z", "orientation_w")}
    write_parquet(labels / "x.chunk_0000" / f"{CLIPS[0]}.obstacle.offline.parquet",
                  {"timestamp_us": [5], "label_class": ["car"], **row})
    # what extract_zips.sh leaves while it works, and after Ctrl-C
    partial = labels / ".x.chunk_0001.extracting"
    partial.mkdir()
    (partial / f"{CLIPS[1]}.obstacle.offline.parquet").write_bytes(b"PAR1 cut off")
    (partial / "inner.zip").write_bytes(b"PK cut off")
    assert CanonicalBronzeBuilder(spark, cfg).build_dynamic_objects() == 1


def test_camera_path_of_a_mounted_archive_opens(iceberg, tmp_path):
    # In fuse mode a chunk can still be zipped. Its video is then readable only below the mount.
    from nvidia_ingestion.canonical_bronze import CanonicalBronzeBuilder
    from nvidia_ingestion.quality_checks import QualityChecker
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    spark, cfg = iceberg
    sensor = "camera_front_wide_120fov"
    mount = tmp_path / "fuse root/camera" / sensor
    zipped, unindexed, extracted = CLIPS
    for folder, clip in ((f"{sensor}.chunk_0007.zip", zipped), (f"{sensor}.chunk_0008.zip", unindexed),
                         (f"{sensor}.chunk_0009", extracted)):
        write_parquet(mount / folder / f"{clip}.{sensor}.timestamps.parquet", {"timestamp": [0, 33_333]})
        # the mount shows everything; the dataset itself holds only the chunk that is extracted
        for place in [mount] + [tmp_path / "camera" / sensor] * (not folder.endswith(".zip")):
            (place / folder).mkdir(parents=True, exist_ok=True)
            (place / folder / f"{clip}.{sensor}.mp4").write_bytes(b"\0\0\0\x18ftypmp42")
    BronzeRegistrar(spark, cfg).register_fuse_sensor(
        f"cam_{sensor}_ts", f"camera/{sensor}", ".timestamps.parquet", str(tmp_path / "fuse root"))
    spark.createDataFrame([(zipped, 7), (extracted, 9)], "clip_id string, chunk long").writeTo(
        full_name(cfg, "bronze", "clip_index")).using("iceberg").create()

    assert CanonicalBronzeBuilder(spark, cfg).build_camera() == 6
    findings = QualityChecker(spark, cfg).check_camera_integrity()
    expect(not findings, f"videos that Camera.filename does not lead to: {findings}")
    paths = {r.clip_id: r.filename for r in spark.table(full_name(cfg, "bronze", "Camera")).collect()}
    expect(paths[extracted] == f"file:{tmp_path}/camera/{sensor}/{sensor}.chunk_0009/{extracted}.{sensor}.mp4",
           f"an extracted chunk keeps its path in the dataset: {paths[extracted]}")


def test_canonical_build_names_the_archives_it_needs(iceberg):
    from nvidia_ingestion.canonical_bronze import CanonicalBronzeBuilder

    spark, cfg = iceberg
    spark.createDataFrame([(CLIPS[0], 0)], "clip_id string, chunk long").writeTo(
        full_name(cfg, "bronze", "clip_index")).using("iceberg").create()
    with pytest.raises(RuntimeError, match="camera archives"):
        CanonicalBronzeBuilder(spark, cfg).build_camera()


@pytest.fixture
def registrar(config, monkeypatch):
    """A registrar without Spark that notes which files each table is registered from."""
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    reg = BronzeRegistrar(MagicMock(), config)
    reg.sources = {}

    def register(table, source, remaining=()):
        batches = [source, *remaining]
        reg.sources[table] = [p for b in batches for p in ([b] if isinstance(b, str) else b)]
        return len(reg.sources[table])

    monkeypatch.setattr(reg, "_register", register)
    return reg


@pytest.mark.parametrize("files,used", [
    (["sensor"], "sensor"), (["feature"], "feature"), (["sensor", "feature"], "feature")],
    ids=["old-release", "new-release", "updated-copy"])
# Release 26.03 has feature_presence.parquet in place of sensor_presence.parquet. Without the
# table sensor_presence, Gold has no sensor_fusion_clip.
def test_sensor_presence_comes_from_either_release(registrar, iceberg, tmp_path, files, used):
    from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester

    for name in files:
        write_parquet(tmp_path / f"metadata/{name}_presence.parquet", {"clip_id": CLIPS[:1], "from": [name]})
    registrar.register_bare_parquets()
    expect(registrar.sources["sensor_presence"] == [f"file://{tmp_path}/metadata/{used}_presence.parquet"],
           f"registered {registrar.sources}")
    spark, cfg = iceberg
    assert NvidiaBronzeIngester(spark, cfg).ingest_metadata()["sensor_presence"] == 1
    row = spark.table(full_name(cfg, "bronze", "sensor_presence")).first()
    expect(row["from"] == used, f"loaded {row}")


def test_upload_through_the_runner_names_what_it_left_out(config, tmp_path, monkeypatch, capsys):
    pytest.importorskip("boto3")
    from nvidia_ingestion import nvidia_runner, stream_to_s3

    write_parquet(tmp_path / "metadata/feature_presence.parquet", {"clip_id": CLIPS})
    chunks = tmp_path / "labels/egomotion"
    write_parquet(chunks / "x.chunk_0001" / f"{CLIPS[1]}.egomotion.parquet", {"timestamp": [0]})
    with zipfile.ZipFile(chunks / "x.chunk_0000.zip", "w") as archive:
        archive.writestr(f"{CLIPS[0]}.egomotion.parquet", "parquet")
    sent = []
    monkeypatch.setattr(stream_to_s3, "_s3_client",
                        lambda *a, **kw: SimpleNamespace(put_object=lambda **put: sent.append(put["Key"])))

    def upload():
        results = nvidia_runner.run_upload_s3(config, SimpleNamespace(s3_prefix="p", dry_run=False))
        capsys.readouterr()
        return nvidia_runner._print_results("UPLOAD", results), capsys.readouterr().out

    complete, said = upload()
    expect(sent == ["p/sensor_presence/sensor_presence.parquet", f"p/egomotion/{CLIPS[0]}.egomotion.parquet"],
           f"sent {sent}")
    expect(not complete and "1 chunks without a zip" in said, f"one of two chunks was sent: {said}")
    (chunks / "x.chunk_0001" / f"{CLIPS[1]}.egomotion.parquet").unlink()
    (chunks / "x.chunk_0001").rmdir()
    complete, said = upload()
    expect(complete, f"everything was sent: {said}")


@pytest.mark.parametrize("way", ["copy", "nfs", "fuse"])
# The tables of an earlier load are still there: a run that went on with a mistyped folder
# built Silver and Gold from them and ended as if everything had been loaded.
def test_a_load_that_finds_nothing_is_an_error(registrar, config, tmp_path, way):
    config.nvidia.source_path = registrar.src = str(tmp_path / "mistyped")
    mount = tmp_path / "fuse"
    (mount / "labels/egomotion/x.chunk_0000.zip").mkdir(parents=True)       # mounted, and empty

    def load():
        if way == "copy":
            pytest.importorskip("pyarrow")
            pytest.importorskip("pyspark")
            from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester
            NvidiaBronzeIngester(None, config).ingest_all()
        elif way == "nfs":
            registrar.register_all_nfs()
        else:
            registrar.register_all_fuse(str(mount))

    with pytest.raises(FileNotFoundError, match="mistyped.*NVIDIA_SOURCE_PATH"):
        load()


def test_mounted_chunk_that_is_being_extracted_is_registered_once(registrar, tmp_path):
    # The mount shows an archive X.zip as a folder, and beside it the folder X that an
    # extraction has begun to fill: every row of the chunk was then registered twice.
    sensor = tmp_path / "fuse/labels/egomotion"
    for name in ("x.chunk_0000.zip/a", "x.chunk_0000.zip/b", "x.chunk_0000/a", "x.chunk_0001/c"):
        (sensor / name).parent.mkdir(parents=True, exist_ok=True)
        (sensor / f"{name}.parquet").write_bytes(b"parquet")
    registrar.register_fuse_sensor("egomotion", "labels/egomotion", fuse_root=str(tmp_path / "fuse"))
    found = [str(p).removeprefix(f"{sensor}/") for p in registrar.sources["egomotion"]]
    expect(found == ["x.chunk_0000.zip/a.parquet", "x.chunk_0000.zip/b.parquet", "x.chunk_0001/c.parquet"],
           f"registered {found}")


@pytest.mark.parametrize("mode", ["nfs", "fuse"])
# One Parquet file lying directly in a sensor folder must not be taken for the whole sensor.
def test_stray_file_does_not_hide_the_chunks(registrar, tmp_path, capsys, mode):
    sensor = tmp_path / "labels/egomotion"
    chunk = sensor / "x.chunk_0000"
    chunk.mkdir(parents=True)
    (sensor / "copy of a.parquet").write_bytes(b"parquet")

    def sources():
        if mode == "nfs":
            registrar.register_nfs_sensor("egomotion", "labels/egomotion")
        else:
            registrar.register_fuse_sensor("egomotion", "labels/egomotion", fuse_root=str(tmp_path))
        return registrar.sources["egomotion"]

    flat = sources()
    expect(flat in ([str(sensor)], [str(sensor / "copy of a.parquet")]),
           f"files directly in the sensor folder are the data when there are no chunks: {flat}")
    (chunk / "a.parquet").write_bytes(b"parquet")
    found = sources()
    expect(found in ([str(chunk)], [str(chunk / "a.parquet")]), f"registered {found}")
    expect("copy of a.parquet" in capsys.readouterr().out, "nothing says which file was ignored")


class Bucket:
    """What S3 registration asks of a Hadoop FileSystem, answered from a list of object keys."""

    def __init__(self, root, keys):
        self.keys = [f"{root}/{key}" for key in keys]

    def _below(self, path):
        folder = path.rstrip("/") + "/"
        return sorted(key.removeprefix(folder) for key in self.keys if key.startswith(folder))

    def exists(self, path):
        return bool(self._below(path))

    def listStatus(self, path):
        return [SimpleNamespace(getPath=lambda name=name: SimpleNamespace(getName=lambda: name),
                                isDirectory=lambda: True)
                for name in dict.fromkeys(key.split("/")[0] for key in self._below(path) if "/" in key)]

    def listFiles(self, path, recursive):
        found = [key for key in self._below(path) if recursive or "/" not in key]
        return SimpleNamespace(
            hasNext=lambda: bool(found),
            next=lambda: SimpleNamespace(getPath=lambda name=found.pop(0): SimpleNamespace(
                getName=lambda: name.rsplit("/", 1)[-1])))


def test_s3_registration_leaves_iceberg_tables_alone(registrar, config, monkeypatch):
    # The catalog keeps its own tables below the same prefix as the uploads. Their data and
    # metadata folders were registered as if they had been uploaded, or stopped the run.
    root = f"s3a://{config.storage.bucket}/nvidia_bronze"
    keys = ["clip_index/clip_index.parquet", "clip_index/metadata/v1.metadata.json",
            "egomotion/a.egomotion.parquet", "egomotion/metadata/v1.metadata.json",
            "sensor_presence/metadata/v1.metadata.json",
            "Camera/data/00000-0.parquet", "Camera/metadata/v1.metadata.json"]
    monkeypatch.setattr(registrar, "_s3_filesystem", lambda uri: (Bucket(root, keys), uri))
    results = registrar.register_all_s3()
    expect(registrar.sources == {t: [f"{root}/{t}/"] for t in ("clip_index", "egomotion")},
           f"registered {registrar.sources}")
    expect({t for t, rows in results.items() if rows} == {"clip_index", "egomotion"}, f"results {results}")

    keys[:] = [k for k in keys if "metadata/" in k]
    with pytest.raises(FileNotFoundError, match="no data of the dataset under s3a://"):
        registrar.register_all_s3()


def test_registration_names_the_tables_that_trino_refuses(iceberg, tmp_path, monkeypatch, capsys):
    # The raw table lidar beside the canonical Lidar is no problem for Spark. Trino compares
    # names without case and refuses both.
    from nvidia_ingestion import register_bronze

    spark, cfg = iceberg
    monkeypatch.setattr(register_bronze, "build_spark_session", lambda *a, **kw: KeepRunning(spark))
    write_parquet(tmp_path / "lidar/lidar_top_360fov/x.chunk_0000" / f"{CLIPS[0]}.lidar.parquet",
                  {"spin_start_timestamp": [1]})
    assert register_bronze.run_nfs_registration(cfg)["lidar"] == 1
    expect("Trino" not in capsys.readouterr().out, "a raw table on its own is no reason for a warning")
    spark.createDataFrame([("clip-a",)], "clip_id string").writeTo(
        full_name(cfg, "bronze", "Lidar")).using("iceberg").create()
    assert register_bronze.run_nfs_registration(cfg)["lidar"] == 1
    said = capsys.readouterr().out
    expect("Lidar/lidar" in said and f"DROP TABLE {full_name(cfg, 'bronze', 'lidar')};" in said,
           f"nothing says that Trino refuses lidar and Lidar, and what to do: {said[-600:]}")


def test_auxiliary_tables_are_found_below_any_folder_name(iceberg, tmp_path, monkeypatch):
    from nvidia_ingestion import aux_registration

    spark, cfg = iceberg
    source = tmp_path / "data set #1 100%"
    cfg.nvidia.source_path = str(source)
    monkeypatch.setattr(aux_registration, "build_spark_session", lambda *a, **kw: KeepRunning(spark))
    for name in ("data_collection", "feature_presence"):
        write_parquet(source / f"metadata/{name}.parquet", {"clip_id": CLIPS, "egomotion.offline": [1] * 3})
    write_parquet(source / "labels/egomotion/x.chunk_0000" / f"{CLIPS[0]}.egomotion.parquet", {"timestamp": [0]})
    found = aux_registration.run_aux_registration(cfg)
    expect(found == {"aux_data_collection": 3, "aux_sensor_presence": 3, "aux_egomotion": 1}, f"{found}")
    flags = spark.table(full_name(cfg, "bronze", "aux_sensor_presence")).select("`egomotion.offline`").collect()
    expect([f[0] for f in flags] == [1] * 3, f"the column with a dot in its name holds {flags}")


def test_unset_radar_flag_does_not_exempt_a_clip_from_the_radar_check(spark_tables):
    from nvidia_ingestion.quality_checks import QualityChecker

    spark, cfg = spark_tables
    clips = "SELECT * FROM VALUES ('one-short'), ('complete') AS t(clip_id)"
    for table, query in {
        "Clip": clips, "Camera": clips, "Lidar": clips, "EgoMotion": clips,
        "Radar": "SELECT * FROM VALUES ('one-short', 'front'), ('complete', 'front'), ('complete', 'rear') "
                 "AS t(clip_id, radar_name)",
        "aux_sensor_presence": "SELECT clip_id, true lidar_top_360fov, true radar_front, true radar_rear, "
                               f"CAST(NULL AS BOOLEAN) radar_side FROM ({clips})",
    }.items():
        spark.sql(f"CREATE TABLE {full_name(cfg, 'bronze', table)} USING parquet AS {query}")
    found = [(r.clip_id, r.status, r.detail) for r in QualityChecker(spark, cfg).check_missing_sensors()]
    expect(found == [("one-short", "FAIL", "Only 1 radar sensors (expected 2)")],
           f"two radars are declared and one is there, but the check reports {found}")


@pytest.fixture
def runner(monkeypatch, capsys):
    """Start nvidia_runner with stand-ins for its steps, which succeed unless a test says
    otherwise. Returns (exit message, output, steps that ran)."""
    from nvidia_ingestion import nvidia_runner

    def start(phase, **outcomes):
        ran = []
        steps = dict(upload_s3={"lidar": (2, 2048)}, register_s3={"lidar": 9}, register_fuse={"lidar": 9},
                     bronze={"lidar": 9}, silver={"lidar": 9}, gold={"lidar_with_ego": 9})
        for step, result in {**steps, **outcomes}.items():
            monkeypatch.setattr(nvidia_runner, f"run_{step}",
                                lambda *a, step=step, result=result, **kw: ran.append(step) or result)
        monkeypatch.setattr(nvidia_runner, "BenchmarkTracker", MagicMock())
        monkeypatch.setattr(sys, "argv", ["nvidia_runner", phase])
        message = None
        try:
            nvidia_runner.main()
        except SystemExit as exc:
            message = exc.code
        return message, capsys.readouterr().out, ran

    return start


def test_upload_ends_with_what_it_sent(runner):
    message, said, _ = runner("upload-s3")
    expect(not message and "lidar: 2 files, 2,048 bytes" in said, f"exit {message!r} after: {said}")


@pytest.mark.parametrize("phase,failure", [
    ("gold", {"gold": {"lidar_with_ego": 9, "radar_ego_fusion": -1}}),
    ("upload-s3", {"upload_s3": {"lidar": (2, 2048), "egomotion": (0, 0)}}),
    ("all", {"bronze": {"lidar": -1}}),
    ("all", {"silver": {"lidar": -1}}),
    ("benchmark", {"gold": {"lidar_with_ego": -1}}),
    ("zerocopy-fuse", {"register_fuse": {"lidar": -1}}),
    ("zerocopy-fuse", {"gold": {"lidar_with_ego": -1}}),
    ("zerocopy-s3", {"upload_s3": {"lidar": (0, 0)}}),
    ("zerocopy-s3", {"silver": {"lidar": -1}}),
])
def test_runner_takes_every_step_and_then_ends_with_the_failure(runner, phase, failure):
    message, said, steps = runner(phase)
    expect(not message, f"{phase} succeeded and ends with {message!r}: {said}")
    message, said, ran = runner(phase, **failure)
    expect(ran == steps, f"after the failure only {ran} of {steps} ran")
    expect(message, f"{phase} ends with status 0 although a table failed: {said}")


def level_results(level, failed=0, error=""):
    """What one level of the scalability benchmark writes."""
    from nvidia_ingestion.scalability_benchmark import ScalePoint, asdict

    return [asdict(ScalePoint(level, 1, 1, phase, tables_ok=3, tables_fail=failed * (phase != "silver"),
                              error=error * (phase == "gold")))
            for phase in ("bronze", "silver", "gold", "total")]


@pytest.mark.parametrize("second,levels,said", [
    ((0, {}), [0, 1, 2], ""),
    ((137, {}), [0], "Level 1 crashed (exit=137)"),
    ((0, {"error": "no space left"}), [0, 1], "ERROR in gold: no space left"),
    ((0, {"failed": 1}), [0, 1, 2], "L1 bronze: 1 of 4 tables failed"),
], ids=["complete", "killed", "phase-failed", "table-failed"])
def test_scalability_sweep_reports_the_status_of_the_levels(tmp_path, second, levels, said):
    # The output of a level goes through grep, whose status says only whether a line matched. The
    # level that was killed left the file of an earlier sweep in the container
    script = (LAKEHOUSE / "nvidia_ingestion/run_scalability.sh").read_text().replace("/tmp/", f"{tmp_path}/")
    (tmp_path / "sweep.sh").write_text(script)
    (tmp_path / "container").mkdir()
    for level, (status, result) in enumerate([(0, {}), second, (0, {})]):
        (tmp_path / f"container/_scale_level_{level}.json").write_text(json.dumps(level_results(level, **result)))
        (tmp_path / f"container/status_{level}").write_text(str(status))
    docker = tmp_path / "docker"
    docker.write_text(f"""#!/bin/bash
if [ "$1" = cp ]; then exec cp "{tmp_path}/container/$(basename "$2")" "$3"; fi
echo "  Bronze: 1.0s, 5 rows"
[[ "$*" =~ --run-level\\ ([0-9]) ]] && exit $(cat "{tmp_path}/container/status_${{BASH_REMATCH[1]}}")
""")
    docker.chmod(0o755)
    run = subprocess.run(["bash", str(tmp_path / "sweep.sh"), "3"], text=True, capture_output=True, timeout=60,
                         env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    held = [r["level"] for r in json.loads((tmp_path / "nvidia_scalability_results.json").read_text())]
    expect(sorted(set(held)) == levels and said in run.stdout, f"levels {held}, and the sweep says: {run.stdout}")
    expect(run.returncode == bool(said), f"the sweep ends with status {run.returncode}: {run.stdout}")


@pytest.mark.parametrize("result,failed", [({}, False), ({"failed": 1}, True), ({"error": "no space"}, True),
                                           (None, True)], ids=["complete", "table", "phase", "crashed"])
def test_scalability_benchmark_ends_with_the_failure_of_a_level(tmp_path, monkeypatch, result, failed):
    from nvidia_ingestion import scalability_benchmark as benchmark

    def level(command, **kwargs):
        if result is not None:
            with open(command[command.index("--level-output") + 1], "w") as f:
                json.dump(level_results(0, **result), f)
        return SimpleNamespace(returncode=int(result is None))

    monkeypatch.setattr(benchmark, "subprocess", SimpleNamespace(run=level, TimeoutExpired=TimeoutError))
    monkeypatch.setattr(sys, "argv", ["scalability_benchmark", "--max-level", "1",
                                      "--output", str(tmp_path / "results.json")])
    try:
        benchmark.main()
        status = 0
    except SystemExit as exc:
        status = exc.code
    expect(bool(status) == failed, f"the level {'failed' if failed else 'succeeded'}, the benchmark ends with {status!r}")
