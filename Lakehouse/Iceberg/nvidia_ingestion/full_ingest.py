#!/usr/bin/env python3
"""
Full zero-copy ingestion: mount zips via ratarmount, register via add_files().

Runs INSIDE the spark-iceberg container with FUSE support. The archives are mounted under
NVIDIA_FUSE_ROOT (default /mnt/nvidia-fuse), in the folders that fuse_mount uses as well
(labels/egomotion, radar/<sensor>, ...); the tables keep the absolute paths, so the mounts
have to stay where they are.

Usage (in /opt/spark; with the full path of the file, from any directory):
    python nvidia_ingestion/full_ingest.py [--max-sensors N] [--max-chunks N]
"""

import argparse
import glob
import json
import os
import resource
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

# ── PySpark imports ──────────────────────────────────────────────────
os.environ.setdefault("PYSPARK_SUBMIT_ARGS", "--driver-memory 4g pyspark-shell")
from pyspark.sql import SparkSession

# Started as a file (python nvidia_ingestion/full_ingest.py), only this folder is on
# the import path, not the one above it, which holds the package.
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)
from nvidia_ingestion.build_gold import named_columns, radar_union_sql, stores_clip_id
from nvidia_ingestion.catalog_errors import is_absent
from nvidia_ingestion.config import DEFAULT_FUSE_ROOT as FUSE_ROOT, NvidiaConfig, NvidiaPipelineConfig
from nvidia_ingestion.fuse_mount import mount_sensor as mount_recursive
from nvidia_ingestion.parquet_registration import register_parquet_files
from nvidia_ingestion.register_bronze import check_catalog, metadata_path
from kaist_ingestion.config import CatalogConfig, StorageConfig


# ── Constants ────────────────────────────────────────────────────────
NFS_ROOT = (
    "/mnt/datax/hub/datasets--nvidia--PhysicalAI-Autonomous-Vehicles"
    "/snapshots/0c8e5b7813562ab6e907e55db6ead3351922073f"
)
BENCHMARK_FILE = "/tmp/full_ingest_benchmark.json"


# ── Benchmark tracking ───────────────────────────────────────────────
@dataclass
class StepMetric:
    name: str
    phase: str
    start: float = 0.0
    elapsed: float = 0.0
    rows: int = 0
    files: int = 0
    bytes_total: int = 0
    rss_mb: float = 0.0


class Benchmark:
    def __init__(self):
        self.steps: List[StepMetric] = []
        self.t0 = time.time()

    def _rss_mb(self) -> float:
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024

    def begin(self, phase: str, name: str) -> StepMetric:
        m = StepMetric(name=name, phase=phase, start=time.time())
        self.steps.append(m)
        return m

    def end(self, m: StepMetric, rows=0, files=0, bytes_total=0):
        m.elapsed = time.time() - m.start
        m.rows = rows
        m.files = files
        m.bytes_total = bytes_total
        m.rss_mb = self._rss_mb()

    def total_elapsed(self) -> float:
        return time.time() - self.t0

    def summary(self) -> str:
        lines = [
            f"\n{'='*70}",
            "FULL INGESTION BENCHMARK SUMMARY",
            f"{'='*70}",
            f"{'Phase':<12} {'Table':<30} {'Rows':>10} {'Files':>7} {'Time':>8} {'RSS_MB':>8}",
            "-" * 70,
        ]
        for s in self.steps:
            lines.append(
                f"{s.phase:<12} {s.name:<30} {s.rows:>10} {s.files:>7} "
                f"{s.elapsed:>7.1f}s {s.rss_mb:>7.0f}"
            )
        lines.append("-" * 70)
        lines.append(f"Total elapsed: {self.total_elapsed():.1f}s")
        return "\n".join(lines)

    def to_json(self) -> dict:
        return {
            "total_elapsed_s": self.total_elapsed(),
            "steps": [
                {
                    "phase": s.phase,
                    "name": s.name,
                    "elapsed_s": s.elapsed,
                    "rows": s.rows,
                    "files": s.files,
                    "bytes_total": s.bytes_total,
                    "rss_mb": s.rss_mb,
                }
                for s in self.steps
            ],
        }


# ── FUSE mount helpers ───────────────────────────────────────────────
def mounted_sensor_files(sensor_dir: str, mount_point: str, max_chunks: int = 0) -> list[Path]:
    """Return files below stable archive names, preserving duplicate member basenames.

    A chunk that is already extracted has no archive any more. The mount shows its folder,
    and its files are part of the sensor like those of the others.
    """
    root = Path(mount_point)
    archives = sorted(Path(sensor_dir).glob("*.zip"))
    has_chunk_dirs = (any((root / z.name).is_dir() or (root / z.stem).is_dir() for z in archives)
                      or any(root.glob("*/*.parquet")))
    loose = sorted(root.glob("*.parquet"))
    if loose and not has_chunk_dirs:
        # Earlier releases could mount a union of files without archive names.
        if max_chunks and (not archives or len(archives) > max_chunks):
            raise ValueError("Archive sampling requires a recursive FUSE mount")
        return loose
    if loose:
        print(f"  [WARN] {root}: the chunks are registered, {len(loose)} Parquet file(s) beside them "
              f"are ignored: {', '.join(p.name for p in loose[:5])}" + (", ..." if len(loose) > 5 else ""))

    zipped = {z.stem for z in archives}
    extracted = [d for d in Path(sensor_dir).iterdir()
                 if d.is_dir() and not d.name.startswith(".") and d.name not in zipped]
    files = []
    for chunk in sorted(archives + extracted, key=lambda p: p.name.removesuffix(".zip"))[:max_chunks or None]:
        directory = root / chunk.name
        if not directory.is_dir():
            directory = root / chunk.stem
        if not directory.is_dir():
            raise FileNotFoundError(f"{chunk.name} is missing from {root}")
        files.extend(sorted(directory.rglob("*.parquet")))
    return files


def mount_sensor(sensor_dir: str, mount_point: str, max_chunks: int = 0,
                 batch_size: int = 100) -> tuple[bool, int]:
    """Mount archives and count the selected files; legacy batch size is no longer needed."""
    if not mount_recursive(sensor_dir, mount_point, "ratarmount"):
        return False, 0
    return True, len(mounted_sensor_files(sensor_dir, mount_point, max_chunks))


def unmount_all():
    """Unmount all FUSE mounts under FUSE_ROOT."""
    if not os.path.isdir(FUSE_ROOT):
        return
    for root, dirs, _ in os.walk(FUSE_ROOT, topdown=False):
        for d in dirs:
            path = os.path.join(root, d)
            if os.path.ismount(path):
                subprocess.run(["fusermount", "-u", path],
                               capture_output=True)


# ── Spark session ────────────────────────────────────────────────────
def build_spark():
    storage, catalog = StorageConfig(), CatalogConfig()     # with the passwords of this installation
    return (
        SparkSession.builder.appName("nvidia-full-ingest")
        .config("spark.sql.defaultCatalog", "iceberg")
        .config("spark.sql.catalog.iceberg",
                "org.apache.iceberg.spark.SparkCatalog")
        .config("spark.sql.catalog.iceberg.catalog-impl",
                "org.apache.iceberg.rest.RESTCatalog")
        .config("spark.sql.catalog.iceberg.uri",
                "http://polaris:8181/api/catalog")
        .config("spark.sql.catalog.iceberg.warehouse", "lakehouse_catalog")
        .config("spark.sql.catalog.iceberg.io-impl",
                "org.apache.iceberg.io.ResolvingFileIO")
        .config("spark.sql.catalog.iceberg.s3.endpoint", "http://minio:9000")
        .config("spark.sql.catalog.iceberg.s3.path-style-access", "true")
        .config("spark.sql.catalog.iceberg.s3.access-key-id", storage.access_key)
        .config("spark.sql.catalog.iceberg.s3.secret-access-key", storage.secret_key)
        .config("spark.sql.catalog.iceberg.oauth2-server-uri",
                "http://polaris:8181/api/catalog/v1/oauth/tokens")
        .config("spark.sql.catalog.iceberg.credential", catalog.credential)
        .config("spark.sql.catalog.iceberg.scope", "PRINCIPAL_ROLE:ALL")
        .config("spark.sql.catalog.iceberg.oauth2.server-uri",
                "http://polaris:8181/api/catalog/v1/oauth/tokens")
        .config("spark.sql.catalog.iceberg.oauth2.credential", catalog.credential)
        .config("spark.sql.catalog.iceberg.oauth2.scope", "PRINCIPAL_ROLE:ALL")
        # Hadoop S3A
        .config("spark.hadoop.fs.s3a.endpoint", "http://minio:9000")
        .config("spark.hadoop.fs.s3a.access.key", storage.access_key)
        .config("spark.hadoop.fs.s3a.secret.key", storage.secret_key)
        .config("spark.hadoop.fs.s3a.path.style.access", "true")
        .config("spark.hadoop.fs.s3a.connection.ssl.enabled", "false")
        .config("spark.hadoop.fs.s3a.impl",
                "org.apache.hadoop.fs.s3a.S3AFileSystem")
        .config("spark.hadoop.fs.s3.impl",
                "org.apache.hadoop.fs.s3a.S3AFileSystem")
        .config("spark.hadoop.fs.s3a.aws.credentials.provider",
                "org.apache.hadoop.fs.s3a.SimpleAWSCredentialsProvider")
        # Tuning
        .config("spark.sql.shuffle.partitions", "200")
        .config("spark.sql.parquet.compression.codec", "zstd")
        .config("spark.sql.extensions",
                "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions")
        .getOrCreate()
    )


# ── Registration helpers ─────────────────────────────────────────────
CAT = "iceberg"
NS_BRONZE = "nvidia_bronze"
NS_SILVER = "nvidia_silver"
NS_GOLD = "nvidia_gold"


ADD_FILES_BATCH = 10_000  # max files per add_files() call to avoid JVM OOM


def register_table(spark, table: str, parquet_uri: str,
                   suffix_filter: str = ".parquet") -> int:
    """Create Iceberg table from Parquet via add_files() (zero-copy).

    Only matching files are imported, in batches at their durable source paths.
    """
    from urllib.parse import unquote

    source = Path(parquet_uri.removeprefix("file://"))
    if parquet_uri.startswith("file://") and not source.exists():
        source = Path(unquote(str(source)))
    files = ([source] if source.is_file() else sorted(source.rglob(f"*{suffix_filter}")))
    return register_selected(spark, table, files, suffix_filter)


def register_selected(spark, table, files, suffix_filter):
    full = f"{CAT}.{NS_BRONZE}.{table}"
    paths = [str(p.resolve() if p.is_symlink() else p.absolute()) for p in files
             if p.is_file() and p.stat().st_size and p.name.endswith(suffix_filter)]
    if not paths:
        return 0

    return register_parquet_files(spark, full, paths, ADD_FILES_BATCH)


def append_to_table(spark, table: str, parquet_uri: str) -> int:
    """Append files to existing Iceberg table via add_files()."""
    full = f"{CAT}.{NS_BRONZE}.{table}"
    spark.sql(
        f"CALL {CAT}.system.add_files("
        f"  table => '{full}',"
        f"  source_table => '`parquet`.`{parquet_uri}`'"
        f")"
    )
    return spark.table(full).count()


# ── Silver views ─────────────────────────────────────────────────────
CLIP_RE = (
    "regexp_extract(input_file_name(), "
    "'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', 1)"
)


def create_silver_views(spark, bronze_tables: List[str]):
    """Create Silver views that add clip_id via input_file_name()."""
    for table in bronze_tables:
        bronze_full = f"{CAT}.{NS_BRONZE}.{table}"
        silver_full = f"{CAT}.{NS_SILVER}.{table}"

        columns = named_columns(spark, bronze_full, "b")
        if stores_clip_id(spark, bronze_full):
            sql = f"SELECT {columns} FROM {bronze_full} b"
        else:
            sql = f"SELECT {columns}, {CLIP_RE} AS clip_id FROM {bronze_full} b"

        spark.sql(f"CREATE OR REPLACE VIEW {silver_full} AS {sql}")
        count = spark.table(silver_full).count()
        print(f"  [SILVER] {silver_full}: {count} rows (view)")


# ── Gold views ───────────────────────────────────────────────────────
def create_gold_views(spark, radar_tables: List[str]):
    """Create Gold views for analytics (zero storage).

    A view whose input was never registered (--max-sensors) is skipped; every other
    failure stops the run.
    """
    lidar, ego, clip_index = (f"{CAT}.{NS_SILVER}.{t}" for t in ("lidar", "egomotion", "clip_index"))

    # 1. lidar_with_ego (if lidar and egomotion exist)
    try:
        spark.table(ego)
        columns = named_columns(spark, lidar, "l")
        sql = (
            f"SELECT {columns}, e.ego_count "
            f"FROM {lidar} l "
            f"LEFT JOIN ("
            f"  SELECT clip_id, count(*) AS ego_count "
            f"  FROM {ego} GROUP BY clip_id"
            f") e ON l.clip_id = e.clip_id"
        )
        spark.sql(f"CREATE OR REPLACE VIEW {CAT}.{NS_GOLD}.lidar_with_ego AS {sql}")
        print(f"  [GOLD] lidar_with_ego view created")
    except Exception as e:
        if not (is_absent(e, lidar) or is_absent(e, ego)):
            raise
        print(f"  [GOLD] lidar_with_ego skipped: {e}")

    # 2. radar_ego_fusion
    if radar_tables:
        try:
            union_sql = radar_union_sql(spark, {
                f"{CAT}.{NS_SILVER}.{rt}": rt.replace("radar_", "", 1) for rt in radar_tables})
            sql = (
                f"SELECT r.*, e.ego_count "
                f"FROM ({union_sql}) r "
                f"LEFT JOIN ("
                f"  SELECT clip_id, count(*) AS ego_count "
                f"  FROM {ego} GROUP BY clip_id"
                f") e ON r.clip_id = e.clip_id"
            )
            spark.sql(f"CREATE OR REPLACE VIEW {CAT}.{NS_GOLD}.radar_ego_fusion AS {sql}")
            print(f"  [GOLD] radar_ego_fusion view created ({len(radar_tables)} radar tables)")
        except Exception as e:
            if not is_absent(e, ego):
                raise
            print(f"  [GOLD] radar_ego_fusion skipped: {e}")

    # 3. sensor_fusion_clip (materialized — uses positional join)
    try:
        columns = named_columns(spark, clip_index, "c")
        sql = f"SELECT {columns} FROM {clip_index} c"
        spark.sql(f"CREATE OR REPLACE VIEW {CAT}.{NS_GOLD}.sensor_fusion_clip AS {sql}")
        print(f"  [GOLD] sensor_fusion_clip view created")
    except Exception as e:
        if not is_absent(e, clip_index):
            raise
        print(f"  [GOLD] sensor_fusion_clip skipped: {e}")


# ── Query benchmarks ─────────────────────────────────────────────────
def benchmark_queries(spark, bench: Benchmark, all_tables: List[str]):
    """Run representative queries across tiers and measure latency."""
    queries = {
        # Bronze: raw scan
        "bronze_clip_count": f"SELECT count(*) FROM {CAT}.{NS_BRONZE}.clip_index",
        "bronze_radar_sample": next(
            (f"SELECT * FROM {CAT}.{NS_BRONZE}.{t} LIMIT 100"
             for t in all_tables if t.startswith("radar_")),
            None,
        ),
        # Silver: view with clip_id derivation
        "silver_clip_count": f"SELECT count(*) FROM {CAT}.{NS_SILVER}.clip_index",
        "silver_clip_filter": (
            f"SELECT count(*) FROM {CAT}.{NS_SILVER}.clip_index "
            f"WHERE clip_id IS NOT NULL"
        ),
    }

    # Add gold queries if tables exist
    for gold_table in ["lidar_with_ego", "radar_ego_fusion", "sensor_fusion_clip"]:
        full = f"{CAT}.{NS_GOLD}.{gold_table}"
        try:
            spark.table(full)
            queries[f"gold_{gold_table}_count"] = (
                f"SELECT count(*) FROM {CAT}.{NS_GOLD}.{gold_table}"
            )
            queries[f"gold_{gold_table}_sample"] = (
                f"SELECT * FROM {CAT}.{NS_GOLD}.{gold_table} LIMIT 10"
            )
        except Exception as e:
            if not is_absent(e, full):
                print(f"  [WARN] {full} is left out, it cannot be opened: {e}")

    print(f"\n{'='*70}")
    print("QUERY LATENCY BENCHMARKS")
    print(f"{'='*70}")

    for name, sql in queries.items():
        if sql is None:
            continue
        m = bench.begin("query", name)
        try:
            result = spark.sql(sql).collect()
            rows = len(result)
            bench.end(m, rows=rows)
            print(f"  {name}: {m.elapsed:.3f}s ({rows} rows)")
        except Exception as e:
            bench.end(m)
            print(f"  {name}: FAILED ({e})")


# ── Main orchestrator ────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-sensors", type=int, default=0,
                        help="Limit number of sensor dirs to mount (0=all)")
    parser.add_argument("--max-chunks", type=int, default=0,
                        help="Limit zip chunks per sensor (0=all)")
    parser.add_argument("--skip-fuse", action="store_true",
                        help="Skip FUSE mounting (use existing mounts)")
    parser.add_argument("--skip-register", action="store_true",
                        help="Skip registration (use existing tables)")
    args = parser.parse_args()

    bench = Benchmark()

    print("\n" + "=" * 70)
    print("NVIDIA PHYSICALAI DATASET — FULL ZERO-COPY INGESTION")
    print(f"  NFS source:   {NFS_ROOT}")
    print(f"  FUSE root:    {FUSE_ROOT}")
    print(f"  max_sensors:  {args.max_sensors or 'ALL'}")
    print(f"  max_chunks:   {args.max_chunks or 'ALL'}")
    print("=" * 70)

    # ── Discover sensors ──────────────────────────────────────────
    sensor_dirs: Dict[str, str] = {}  # table_name → nfs_dir

    # Radar
    radar_dir = os.path.join(NFS_ROOT, "radar")
    if os.path.isdir(radar_dir):
        for sub in sorted(os.listdir(radar_dir)):
            full = os.path.join(radar_dir, sub)
            if os.path.isdir(full):
                safe = sub.replace("-", "_")
                # Avoid double-prefix: "radar_front_center_srr_0" not "radar_radar_front_center_srr_0"
                sensor_dirs[safe] = full

    # Lidar
    lidar_dir = os.path.join(NFS_ROOT, "lidar", "lidar_top_360fov")
    if os.path.isdir(lidar_dir):
        sensor_dirs["lidar"] = lidar_dir

    # Egomotion
    ego_dir = os.path.join(NFS_ROOT, "labels", "egomotion")
    if os.path.isdir(ego_dir):
        sensor_dirs["egomotion"] = ego_dir

    # Camera — each sensor has .timestamps.parquet and .blurred_boxes.parquet
    # plus .mp4 videos. We register timestamps and blur as separate tables.
    cam_dir = os.path.join(NFS_ROOT, "camera")
    if os.path.isdir(cam_dir):
        for sub in sorted(os.listdir(cam_dir)):
            full = os.path.join(cam_dir, sub)
            if os.path.isdir(full):
                safe = sub.replace("-", "_")
                sensor_dirs[f"cam_{safe}_ts"] = (full, ".timestamps.parquet")
                sensor_dirs[f"cam_{safe}_blur"] = (full, ".blurred_boxes.parquet")

    if args.max_sensors:
        # Prioritize egomotion and lidar (needed for gold views), then radar
        priority = ["egomotion", "lidar"]
        keys = [k for k in priority if k in sensor_dirs]
        remaining = [k for k in sorted(sensor_dirs.keys()) if k not in keys]
        keys.extend(remaining)
        keys = keys[:args.max_sensors]
        sensor_dirs = {k: sensor_dirs[k] for k in keys}

    print(f"\nDiscovered {len(sensor_dirs)} sensor entries")
    for name in sorted(sensor_dirs.keys()):
        entry = sensor_dirs[name]
        path = entry[0] if isinstance(entry, tuple) else entry
        print(f"  {name}: {path}")
    if not sensor_dirs and not args.skip_register:
        sys.exit(f"No sensor folders (radar, lidar, labels/egomotion, camera) under {NFS_ROOT}: "
                 "nothing to ingest.")

    # ── Build Spark session ───────────────────────────────────────
    print("\n[SPARK] Building session...")
    spark = build_spark()
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {CAT}.{NS_BRONZE}")
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {CAT}.{NS_SILVER}")
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {CAT}.{NS_GOLD}")

    all_bronze_tables = []
    radar_tables = []
    without_rows = []

    if not args.skip_register:
        # ── Phase 1: Register bare Parquets (no FUSE needed) ──────
        print(f"\n{'='*70}")
        print("[PHASE 1] Register bare Parquet tables from NFS")
        print(f"{'='*70}")

        bare_tables = {
            "clip_index": f"{NFS_ROOT}/clip_index.parquet",
            "data_collection": f"{NFS_ROOT}/metadata/data_collection.parquet",
            "sensor_presence": metadata_path(NFS_ROOT, "metadata/sensor_presence.parquet"),
        }
        cal_tables = {
            "camera_intrinsics": f"{NFS_ROOT}/calibration/camera_intrinsics",
            "sensor_extrinsics": f"{NFS_ROOT}/calibration/sensor_extrinsics",
            "vehicle_dimensions": f"{NFS_ROOT}/calibration/vehicle_dimensions",
        }

        for table, nfs_path in {**bare_tables, **cal_tables}.items():
            m = bench.begin("bronze", table)
            print(f"\n  [{table}]")
            if not os.path.exists(nfs_path):
                print(f"    [SKIP] {nfs_path} not found")
                bench.end(m)
                continue
            try:
                uri = f"file://{nfs_path}"
                rows = register_table(spark, table, uri)
                bench.end(m, rows=rows)
                if not rows:
                    print(f"    [SKIP] no rows in {nfs_path}")
                    continue
                all_bronze_tables.append(table)
                print(f"    [OK] {rows} rows in {m.elapsed:.1f}s")
            except Exception as e:
                bench.end(m)
                print(f"    [FAIL] {e}")
                raise

        # ── Phase 2: Mount & register sensor data ─────────────────
        print(f"\n{'='*70}")
        print("[PHASE 2] Mount zip archives & register sensor data")
        print(f"{'='*70}")

        # Group camera entries by source dir (same dir, different suffix)
        sensor_files = {}

        for table in sorted(sensor_dirs):
            entry = sensor_dirs[table]
            nfs_dir, suffix_filter = entry if isinstance(entry, tuple) else (entry, ".parquet")
            if nfs_dir not in sensor_files:
                # the place where fuse_mount and register_bronze have it
                mount_point = os.path.join(FUSE_ROOT, os.path.relpath(nfs_dir, NFS_ROOT))
                m_mount = bench.begin("mount", os.path.basename(nfs_dir))
                if not args.skip_fuse and not mount_recursive(nfs_dir, mount_point, "ratarmount"):
                    raise RuntimeError(f"Could not mount {nfs_dir} at {mount_point}")
                if not os.path.ismount(mount_point):
                    raise RuntimeError(f"Expected a FUSE mount at {mount_point}")
                sensor_files[nfs_dir] = mounted_sensor_files(nfs_dir, mount_point, args.max_chunks)
                bench.end(m_mount, files=len(sensor_files[nfs_dir]))

            # Register in Iceberg
            m_reg = bench.begin("bronze", table)
            print(f"  [{table}] Registering via add_files()...")
            try:
                rows = register_selected(spark, table, sensor_files[nfs_dir], suffix_filter)
                bench.end(m_reg, rows=rows)
                if not rows:
                    print(f"    [SKIP] no rows in *{suffix_filter} files of {nfs_dir}")
                    without_rows.append(table)
                    continue
                all_bronze_tables.append(table)
                if table.startswith("radar_"):
                    radar_tables.append(table)
                print(f"    [OK] {rows} rows in {m_reg.elapsed:.1f}s")
            except Exception as e:
                bench.end(m_reg)
                print(f"    [FAIL] {e}")
                raise
    else:
        # Discover the raw bronze tables. The pipeline keeps its own tables in the same namespace,
        # and its Silver views leave out the clips that failed its quality checks.
        from nvidia_ingestion.canonical_bronze import CANONICAL_TABLES
        existing = [
            r[1] for r in
            spark.sql(f"SHOW TABLES IN {CAT}.{NS_BRONZE}").collect()
            if r[1] not in CANONICAL_TABLES
        ]
        if not existing:
            sys.exit(f"No raw tables in {CAT}.{NS_BRONZE}: run once without --skip-register.")
        all_bronze_tables = existing
        radar_tables = [t for t in existing if t.startswith("radar_")]

    # ── Phase 3: Silver views ─────────────────────────────────────
    print(f"\n{'='*70}")
    print("[PHASE 3] Create Silver views (clip_id via input_file_name)")
    print(f"{'='*70}")
    m = bench.begin("silver", "all_views")
    create_silver_views(spark, all_bronze_tables)
    bench.end(m)

    # ── Phase 4: Gold views ───────────────────────────────────────
    print(f"\n{'='*70}")
    print("[PHASE 4] Create Gold views (zero storage)")
    print(f"{'='*70}")
    m = bench.begin("gold", "all_views")
    create_gold_views(spark, radar_tables)
    bench.end(m)
    check_catalog(spark, NvidiaPipelineConfig(spark_catalog_name=CAT, nvidia=NvidiaConfig(
        namespace_bronze=NS_BRONZE, namespace_silver=NS_SILVER, namespace_gold=NS_GOLD)))

    # ── Phase 5: Query benchmarks ─────────────────────────────────
    print(f"\n{'='*70}")
    print("[PHASE 5] Query latency benchmarks")
    print(f"{'='*70}")
    benchmark_queries(spark, bench, all_bronze_tables)

    # ── Summary ───────────────────────────────────────────────────
    print(bench.summary())

    # Save benchmark to JSON
    with open(BENCHMARK_FILE, "w") as f:
        json.dump(bench.to_json(), f, indent=2)
    print(f"\nBenchmark saved to {BENCHMARK_FILE}")

    spark.stop()
    if without_rows:
        sys.exit(f"No data found, and nothing registered, for: {', '.join(without_rows)}")


if __name__ == "__main__":
    main()
