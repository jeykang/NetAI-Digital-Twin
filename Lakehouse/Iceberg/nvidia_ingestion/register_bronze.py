"""
True zero-copy Bronze registration via Iceberg's add_files() procedure.

Creates Bronze Iceberg tables by registering existing Parquet files
without rewriting any data.  Only Iceberg metadata (manifests, snapshots)
is created.  Works with:

  - FUSE-mounted zip archives (Option 1 — data stays on NFS)
  - S3/MinIO paths (Option 2 — after byte-stream upload)

Since clip_id is now derived at query time by Silver views (via
input_file_name()), Bronze tables no longer need it.  This means ALL
tables — including sensor data — can use add_files() for true zero-copy
registration.

Runs INSIDE the Spark container (via docker exec).

Usage:
    python -m nvidia_ingestion.register_bronze nfs
    python -m nvidia_ingestion.register_bronze fuse
    python -m nvidia_ingestion.register_bronze s3
    python -m nvidia_ingestion.register_bronze fuse --max-chunks 2

Started like this, the raw tables go into the Bronze namespace itself, where
transform_silver, canonical_bronze and the benchmark programs read them. The full pipeline
(nvidia_ingestion.pipeline) keeps its raw tables apart, in <bronze namespace>_raw, because
two of the names, lidar and egomotion, differ from the canonical Lidar and EgoMotion only
in case. Spark can tell them apart, but Trino refuses both of such a pair ("Duplicate
table names are not supported"), and the same goes for the views over them in Silver and
Gold. If you use only the pipeline now, drop the raw ones, in this order, in Spark and
without PURGE, for the tables refer to the dataset's own files (the same for egomotion):

    DROP VIEW iceberg.nvidia_gold.lidar_with_ego;   -- and radar_ego_fusion, if they are views
    DROP VIEW iceberg.nvidia_gold.lidar;            -- if Gold scoring has made one
    DROP VIEW iceberg.nvidia_silver.lidar;
    DROP TABLE iceberg.nvidia_bronze.lidar;

Do not do this from Trino: its DROP TABLE asks the catalog to purge the files. A load
prints the statements for what is there, never one for a table in <bronze namespace>_raw:
the pipeline reads those. While nvidia_runner is in use, keep the raw ones: its Gold tables
are built from these Silver views.
"""

import argparse
import glob
import os
from pathlib import Path
from typing import Dict, List, Optional

from .parquet_registration import add_parquet_files, register_batches
from .benchmark import BenchmarkTracker
from .config import DEFAULT_FUSE_ROOT, NvidiaPipelineConfig, build_spark_session, create_namespaces
from .trino_views import warn_of_misnamed_views


# ---------------------------------------------------------------------------
# Table registry
# ---------------------------------------------------------------------------

# Bare parquet files (not in zips) — on NFS directly
BARE_PARQUET_TABLES = {
    "clip_index": "clip_index.parquet",
    "data_collection": "metadata/data_collection.parquet",
    "sensor_presence": "metadata/sensor_presence.parquet",
}
# Release 26.03 of the dataset replaced this file by one with the same flags and more
RENAMED_FILES = {"metadata/sensor_presence.parquet": "metadata/feature_presence.parquet"}

CALIBRATION_TABLES = {
    "camera_intrinsics": "calibration/camera_intrinsics",
    "sensor_extrinsics": "calibration/sensor_extrinsics",
    "vehicle_dimensions": "calibration/vehicle_dimensions",
}


SET_SOURCE = "NVIDIA_SOURCE_PATH has to name the folder that holds clip_index.parquet."


def metadata_path(source: str, rel_path: str) -> str:
    """Where a metadata file is: under its new name if this copy of the dataset has that."""
    renamed = os.path.join(source, RENAMED_FILES.get(rel_path, rel_path))
    return renamed if os.path.exists(renamed) else os.path.join(source, rel_path)


# What fuse_mount puts under the mount root: the chunk folders of every sensor
FUSE_CHUNKS = ("labels/egomotion/*", "lidar/lidar_top_360fov/*", "radar/*/*", "camera/*/*")


def require_mounts(fuse_root: str, patterns=FUSE_CHUNKS) -> None:
    """Raise FileNotFoundError when nothing that matches `patterns` is mounted under
    `fuse_root`.

    Going on with zero rows for every sensor left the tables of an earlier registration
    in place, and Silver and Gold then ran on old or missing sensor data.
    """
    found = (p for pattern in patterns for p in glob.iglob(os.path.join(fuse_root, pattern)))
    if not any(os.path.isdir(p) or p.endswith(".parquet") for p in found):
        raise FileNotFoundError(
            f"no mounted sensor archives under {fuse_root!r} ({', '.join(patterns)}): nothing "
            f"would be registered. "
            f"Mount them there first (python -m nvidia_ingestion.fuse_mount mount --all "
            f"--fuse-root {fuse_root}), or pass the root they are mounted under with "
            f"--fuse-root / NVIDIA_FUSE_ROOT.")


def require_rows(results: Dict[str, int], source: str, advice: str) -> Dict[str, int]:
    """`results`, or FileNotFoundError when nothing at all was loaded.

    The tables of an earlier load are still there then, and a run that went on built
    Silver and Gold from them as if the load had succeeded.
    """
    if not any(results.values()):
        raise FileNotFoundError(f"no data of the dataset under {source}: nothing was loaded. {advice}")
    return results


def _objects(spark, namespace: str) -> Dict[str, str]:
    """name -> TABLE or VIEW, for what a namespace holds. An Iceberg catalog leaves its
    views out of SHOW TABLES."""
    kinds = {row[1]: "TABLE" for row in spark.sql(f"SHOW TABLES IN {namespace}").collect()}
    try:
        views = spark.sql(f"SHOW VIEWS IN {namespace}").collect()
    except Exception as exc:
        if "does not support views" not in str(exc):
            raise
        views = []
    # (namespace, name, isTemporary)
    kinds.update((row[1], "VIEW") for row in views if not (len(row) > 2 and row[2]))
    return kinds


def warn_of_name_clashes(spark, config: NvidiaPipelineConfig) -> None:
    """Print which tables and views Trino refuses, because their names differ only in case,
    and how to drop the raw ones (see the top of this file)."""
    clashes, held = [], {}
    for name in (config.nvidia.namespace_bronze, config.nvidia.namespace_silver,
                 config.nvidia.namespace_gold):
        namespace = f"{config.spark_catalog_name}.{name}"
        try:
            held[namespace] = _objects(spark, namespace)
        except Exception as exc:
            print(f"  [WARN] {namespace} was not checked for names that differ only in case: "
                  f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}")
            continue
        clashes += [(namespace, other) for other in sorted(held[namespace])
                    if other != other.lower() and other.lower() in held[namespace]]
    if not clashes:
        return
    print(f"  [WARN] Trino refuses these, because their names differ only in case (\"Duplicate table "
          f"names are not supported\"): "
          f"{', '.join(f'{namespace}.{name}/{name.lower()}' for namespace, name in clashes)}. "
          f"Spark can tell them apart. The lower-case ones come from nvidia_runner, register_bronze or "
          f"full_ingest. If you use only nvidia_ingestion.pipeline now, drop them and what reads them "
          f"in this order, in Spark and without PURGE (a registered table refers to the dataset's own "
          f"files), and not from Trino, which purges:")
    # What reads a table goes before it: Gold scoring copies every view of Silver, and fails
    # on one whose table is gone. The first two are views if build_gold made them as such.
    gold = f"{config.spark_catalog_name}.{config.nvidia.namespace_gold}"
    drops = [(gold, name) for name in ("lidar_with_ego", "radar_ego_fusion")
             if held.get(gold, {}).get(name) == "VIEW"]
    for raw in sorted({name.lower() for _, name in clashes}):
        # A table goes only where it is one of such a pair. The pipeline registers its raw
        # tables under these names too, in a Bronze namespace of their own.
        drops += [(namespace, raw) for namespace in reversed(held)
                  if held[namespace].get(raw) == "VIEW"
                  or any(where == namespace and name.lower() == raw for where, name in clashes)]
    for namespace, name in drops:
        print(f"           DROP {held[namespace][name]} {namespace}.{name};")


def check_catalog(spark, config: NvidiaPipelineConfig) -> None:
    """What a load says about the catalog it leaves behind: names that Trino refuses, and
    views that do not fit the new tables."""
    warn_of_name_clashes(spark, config)
    warn_of_misnamed_views(spark, config)


# ---------------------------------------------------------------------------
# Registration engine
# ---------------------------------------------------------------------------

class BronzeRegistrar:
    """Registers Parquet files into Bronze Iceberg tables via add_files().

    True zero-copy: no data is read, deserialized, or rewritten.  Only
    Iceberg manifests and snapshots are created, pointing at the existing
    Parquet files on FUSE or S3.
    """

    def __init__(self, spark, config: NvidiaPipelineConfig,
                 tracker: Optional[BenchmarkTracker] = None):
        self.spark = spark
        self.config = config
        self.cat = config.spark_catalog_name
        self.ns = config.nvidia.namespace_bronze
        self.src = config.nvidia.source_path
        self.tracker = tracker
        self._limit_chunks = config.nvidia.max_zip_chunks or None

    def _full(self, table: str) -> str:
        return f"{self.cat}.{self.ns}.{table}"

    def _register(self, table: str, source: str | list[str], remaining=()) -> int:
        """Publish the complete selection only after all imports succeed."""
        return register_batches(self.spark, self._full(table), source, remaining, self._append_files)

    def _append_files(self, staged_table, source: str | list[str]) -> None:
        add_parquet_files(self.spark, staged_table, source)

    def _s3_filesystem(self, uri: str):
        """Hadoop FileSystem and Path for an s3a:// URI."""
        jvm = self.spark._jvm
        fs = jvm.org.apache.hadoop.fs.FileSystem.get(
            jvm.java.net.URI(uri), self.spark._jsc.hadoopConfiguration())
        return fs, jvm.org.apache.hadoop.fs.Path(uri)

    def _s3_source(self, table: str, s3_prefix: str) -> Optional[str]:
        """URI of a table's uploaded files, or None when nothing was uploaded for it.

        The upload skips a metadata file that the local dataset does not have (for
        example because only a part of it was downloaded), so its prefix
        does not exist. Registering it anyway raised on the missing path and stopped
        the whole S3 registration before any sensor table.

        The upload puts the Parquet files directly into the folder. A folder that has
        them only further down (data/, metadata/) is an Iceberg table that the catalog
        keeps under the same prefix, not an upload.
        """
        uri = f"s3a://{self.config.storage.bucket}/{s3_prefix}/{table}/"
        fs, path = self._s3_filesystem(uri)
        if not fs.exists(path):
            return None
        files = fs.listFiles(path, False)
        while files.hasNext():
            if files.next().getPath().getName().endswith(".parquet"):
                return uri
        return None

    # -- Bare Parquet registration ---------------------------------------------

    def register_bare_parquets(self, mode: str = "fuse", s3_prefix: str = "nvidia_bronze") -> Dict[str, int]:
        """Register bare Parquet files (not inside zips)."""
        results = {}
        for table, rel_path in BARE_PARQUET_TABLES.items():
            print(f"[REGISTER] {table}")
            if self.tracker:
                self.tracker.begin("bronze", table)

            if mode == "fuse":
                src_path = metadata_path(self.src, rel_path)
                if not os.path.exists(src_path):
                    print(f"  [SKIP] {src_path} not found")
                    results[table] = 0
                    if self.tracker:
                        self.tracker.end()
                    continue
                uri = f"file://{src_path}"
                bytes_in = os.path.getsize(src_path)
            else:
                uri = self._s3_source(table, s3_prefix)
                if uri is None:
                    print(f"  [SKIP] nothing uploaded under {s3_prefix}/{table}/")
                    results[table] = 0
                    if self.tracker:
                        self.tracker.end()
                    continue
                bytes_in = 0

            rows = self._register(table, uri)
            if self.tracker:
                self.tracker.end(rows_out=rows, bytes_in=bytes_in)
            print(f"  [DONE] {self._full(table)}: {rows} rows")
            results[table] = rows
        return results

    # -- Calibration registration ----------------------------------------------

    def register_calibration(self, mode: str = "fuse", s3_prefix: str = "nvidia_bronze") -> Dict[str, int]:
        results = {}
        for table, rel_dir in CALIBRATION_TABLES.items():
            print(f"[REGISTER] {table}")
            if self.tracker:
                self.tracker.begin("bronze", table)

            if mode == "fuse":
                src_dir = os.path.join(self.src, rel_dir)
                if not os.path.isdir(src_dir):
                    print(f"  [SKIP] {src_dir} not found")
                    results[table] = 0
                    if self.tracker:
                        self.tracker.end()
                    continue
                uri = f"file://{src_dir}"
                parquets = sorted(glob.glob(os.path.join(src_dir, "*.parquet")))
                bytes_in = sum(os.path.getsize(p) for p in parquets)
            else:
                uri = self._s3_source(table, s3_prefix)
                if uri is None:
                    print(f"  [SKIP] nothing uploaded under {s3_prefix}/{table}/")
                    results[table] = 0
                    if self.tracker:
                        self.tracker.end()
                    continue
                bytes_in = 0

            rows = self._register(table, uri)
            if self.tracker:
                self.tracker.end(rows_out=rows, bytes_in=bytes_in)
            print(f"  [DONE] {self._full(table)}: {rows} rows")
            results[table] = rows
        return results

    def _chunks_or_flat(self, base: str, chunks: List[str]) -> List[str]:
        """The chunk folders of a sensor, or the sensor folder itself when its Parquet
        files lie directly in it.

        With chunk folders present, a Parquet file beside them belongs to no chunk (a copy
        somebody left there, say). It is named and left out; it must not hide the chunks.
        """
        loose = sorted(glob.glob(os.path.join(base, "*.parquet")))
        if not loose:
            return chunks
        if not any(glob.glob(os.path.join(d, "*.parquet")) for d in chunks):
            return [base]
        print(f"  [WARN] {base}: the chunk folders are registered, {len(loose)} Parquet file(s) "
              f"beside them are ignored: {', '.join(os.path.basename(p) for p in loose[:5])}"
              + (", ..." if len(loose) > 5 else ""))
        return chunks

    # -- FUSE-based sensor registration ----------------------------------------

    def _find_fuse_dirs(self, sensor_subdir: str,
                        fuse_root: str) -> List[str]:
        """Find FUSE-mounted chunk directories for a sensor.

        With ratarmount --recursive, each zip archive in the source dir
        appears as a directory named ``<name>.zip/`` under the mount point,
        containing the zip's files.  E.g.:
            <fuse_root>/labels/egomotion/egomotion.chunk_0003.zip/

        A chunk whose extraction is running, or was stopped, is there twice: as the
        mounted archive and as the plain folder egomotion.chunk_0003/. The archive holds
        all of its files, the folder perhaps not, so only the archive is used.
        """
        base = os.path.join(fuse_root, sensor_subdir)
        if not os.path.isdir(base):
            return []
        # ratarmount --recursive: subdirs named *.zip or chunk_* etc
        subdirs = sorted(
            d for d in glob.glob(os.path.join(base, "*"))
            if os.path.isdir(d)
        )
        zipped = {d.removesuffix(".zip") for d in subdirs if d.endswith(".zip")}
        subdirs = self._chunks_or_flat(base, [d for d in subdirs if d not in zipped])
        if self._limit_chunks and subdirs:
            subdirs = subdirs[:self._limit_chunks]
        return subdirs

    def register_fuse_sensor(
        self, table: str, sensor_subdir: str, suffix_filter: str = ".parquet",
        fuse_root: str = DEFAULT_FUSE_ROOT, batch_size: int = 5000,
    ) -> int:
        """Import FUSE files in batches while retaining their mounted paths."""
        if self.tracker:
            self.tracker.begin("bronze", table)
        dirs = self._find_fuse_dirs(sensor_subdir, fuse_root)
        return self._register_per_dir(table, dirs, suffix_filter, batch_size=batch_size)

    def _register_per_dir(self, table: str, dirs: List[str],
                          suffix_filter: str = ".parquet", batch_size: int = 0) -> int:
        """Use a directory only if every visible member belongs to the import."""
        def sources():
            pending = []
            for directory in dirs:
                entries = [p for p in Path(directory).iterdir()
                           if not p.name.startswith((".", "_"))]
                selected = sorted(str(p) for p in entries
                                  if p.name.endswith(suffix_filter) and p.is_file() and p.stat().st_size)
                if not selected:
                    continue
                if batch_size:
                    # FUSE registrars batch many small files across archive boundaries.
                    pending.extend(selected)
                    while len(pending) >= batch_size:
                        yield pending[:batch_size]
                        del pending[:batch_size]
                elif len(selected) == len(entries):
                    yield str(Path(directory).absolute())
                else:
                    yield selected
            if pending:
                yield pending

        batches = iter(sources())
        first = next(batches, None)
        rows = self._register(table, first, batches) if first is not None else 0
        if self.tracker:
            self.tracker.end(rows_out=rows)
        return rows

    # -- NFS-based sensor registration -----------------------------------------

    def _find_nfs_chunk_dirs(self, sensor_subdir: str) -> List[str]:
        """Find extracted chunk directories for a sensor on NFS.

        NFS layout (after zip extraction):
            <source_path>/labels/egomotion/egomotion.chunk_0000/
            <source_path>/lidar/lidar_top_360fov/lidar_top_360fov.chunk_0003/
            <source_path>/radar/radar_corner_front_left_srr_0/radar_...chunk_0003/

        Each chunk dir contains per-clip parquet files.
        """
        base = os.path.join(self.src, sensor_subdir)
        if not os.path.isdir(base):
            return []
        subdirs = sorted(
            d for d in glob.glob(os.path.join(base, "*"))
            if os.path.isdir(d)
        )
        # Filter to dirs that contain non-empty parquets.
        # Some NFS chunks may have 0-byte stub files from incomplete
        # extraction — skip those to avoid add_files() errors.
        def _has_real_parquets(d):
            parquets = glob.glob(os.path.join(d, "*.parquet"))
            return any(os.path.getsize(p) > 0 for p in parquets)
        subdirs = self._chunks_or_flat(base, [d for d in subdirs if _has_real_parquets(d)])
        if self._limit_chunks and subdirs:
            subdirs = subdirs[:self._limit_chunks]
        return subdirs

    def register_nfs_sensor(
        self,
        table: str,
        sensor_subdir: str,
        suffix_filter: str = ".parquet",
    ) -> int:
        """Register sensor Parquets from extracted NFS chunk dirs via add_files().

        Complete homogeneous chunks can be imported by directory. Other chunks
        supply an explicit list of matching, nonempty source files to Iceberg.
        """
        print(f"[REGISTER] {table} (add_files, NFS)")
        if self.tracker:
            self.tracker.begin("bronze", table)

        dirs = self._find_nfs_chunk_dirs(sensor_subdir)
        if not dirs:
            print(f"  [SKIP] no NFS data for {sensor_subdir}")
            if self.tracker:
                self.tracker.end()
            return 0

        # The importer selects matching nonempty members at their original paths.
        return self._register_per_dir(table, dirs, suffix_filter=suffix_filter)

    def register_all_nfs(self) -> Dict[str, int]:
        """Register all Bronze tables from extracted NFS directories.

        Uses source_path (config.nvidia.source_path) as the root for both
        bare parquets and sensor chunk directories. Raises FileNotFoundError
        when there is nothing to register.
        """
        results = {}

        # Bare Parquets (directly on NFS — same as fuse mode)
        results.update(self.register_bare_parquets(mode="fuse"))

        # Calibration directories
        results.update(self.register_calibration(mode="fuse"))

        # Egomotion
        results["egomotion"] = self.register_nfs_sensor(
            "egomotion", "labels/egomotion",
        )

        # Lidar
        results["lidar"] = self.register_nfs_sensor(
            "lidar", "lidar/lidar_top_360fov",
        )

        # Radar (discover sensors dynamically)
        radar_root = os.path.join(self.src, "radar")
        if os.path.isdir(radar_root):
            for sensor in sorted(os.listdir(radar_root)):
                sensor_path = os.path.join(radar_root, sensor)
                if os.path.isdir(sensor_path):
                    safe = sensor.replace("-", "_")
                    results[f"radar_{safe}"] = self.register_nfs_sensor(
                        f"radar_{safe}", f"radar/{sensor}",
                    )

        # Camera metadata (timestamps + blur boxes)
        cam_root = os.path.join(self.src, "camera")
        if os.path.isdir(cam_root):
            for sensor in sorted(os.listdir(cam_root)):
                sensor_path = os.path.join(cam_root, sensor)
                if os.path.isdir(sensor_path):
                    safe = sensor.replace("-", "_")
                    results[f"cam_{safe}_ts"] = self.register_nfs_sensor(
                        f"cam_{safe}_ts", f"camera/{sensor}",
                        suffix_filter=".timestamps.parquet",
                    )
                    results[f"cam_{safe}_blur"] = self.register_nfs_sensor(
                        f"cam_{safe}_blur", f"camera/{sensor}",
                        suffix_filter=".blurred_boxes.parquet",
                    )

        return require_rows(results, self.src, SET_SOURCE)

    # -- S3-based sensor registration ------------------------------------------

    def register_s3_sensor(self, table: str, s3_prefix: str) -> int:
        """Register sensor Parquets from S3 via add_files()."""
        print(f"[REGISTER] {table} (add_files, S3)")
        if self.tracker:
            self.tracker.begin("bronze", table)

        s3_uri = f"s3a://{self.config.storage.bucket}/{s3_prefix}"
        rows = self._register(table, s3_uri)

        if self.tracker:
            self.tracker.end(rows_out=rows)
        print(f"  [DONE] {self._full(table)}: {rows} rows")
        return rows

    # -- Full registration orchestrators ----------------------------------------

    def register_all_fuse(self, fuse_root: str = DEFAULT_FUSE_ROOT) -> Dict[str, int]:
        """Register all Bronze tables from FUSE-mounted sources.

        Raises FileNotFoundError when nothing is mounted under `fuse_root`.
        """
        require_mounts(fuse_root)
        results = {}

        # Bare Parquets (directly on NFS)
        results.update(self.register_bare_parquets(mode="fuse"))

        # Calibration directories
        results.update(self.register_calibration(mode="fuse"))

        # Egomotion
        results["egomotion"] = self.register_fuse_sensor(
            "egomotion", "labels/egomotion", fuse_root=fuse_root,
        )

        # Lidar
        results["lidar"] = self.register_fuse_sensor(
            "lidar", "lidar/lidar_top_360fov", fuse_root=fuse_root,
        )

        # Radar (discover sensors dynamically)
        radar_root = os.path.join(fuse_root, "radar")
        if os.path.isdir(radar_root):
            for sensor in sorted(os.listdir(radar_root)):
                sensor_path = os.path.join(radar_root, sensor)
                if os.path.isdir(sensor_path):
                    safe = sensor.replace("-", "_")
                    results[f"radar_{safe}"] = self.register_fuse_sensor(
                        f"radar_{safe}", f"radar/{sensor}",
                        fuse_root=fuse_root,
                    )

        # Camera metadata (timestamps + blur boxes)
        cam_root = os.path.join(fuse_root, "camera")
        if os.path.isdir(cam_root):
            for sensor in sorted(os.listdir(cam_root)):
                sensor_path = os.path.join(cam_root, sensor)
                if os.path.isdir(sensor_path):
                    safe = sensor.replace("-", "_")
                    results[f"cam_{safe}_ts"] = self.register_fuse_sensor(
                        f"cam_{safe}_ts", f"camera/{sensor}",
                        suffix_filter=".timestamps.parquet",
                        fuse_root=fuse_root,
                    )
                    results[f"cam_{safe}_blur"] = self.register_fuse_sensor(
                        f"cam_{safe}_blur", f"camera/{sensor}",
                        suffix_filter=".blurred_boxes.parquet",
                        fuse_root=fuse_root,
                    )

        return require_rows(results, f"{self.src} and {fuse_root}", SET_SOURCE)

    def register_all_s3(self, s3_prefix: str = "nvidia_bronze") -> Dict[str, int]:
        """Register all Bronze tables from S3 paths (after upload).

        Raises FileNotFoundError when nothing was uploaded under `s3_prefix`.
        """
        results = {}

        results.update(self.register_bare_parquets(mode="s3", s3_prefix=s3_prefix))
        results.update(self.register_calibration(mode="s3", s3_prefix=s3_prefix))

        # Discover uploaded sensor tables from S3
        s3_base = f"s3a://{self.config.storage.bucket}/{s3_prefix}"
        fs, base_path = self._s3_filesystem(s3_base)
        statuses = fs.listStatus(base_path)
        subdirs = [s.getPath().getName() for s in statuses if s.isDirectory()]

        skip = set(BARE_PARQUET_TABLES) | set(CALIBRATION_TABLES)
        for table_dir in sorted(subdirs):
            if table_dir in skip:
                continue
            if self._s3_source(table_dir, s3_prefix) is None:
                print(f"[SKIP] {s3_prefix}/{table_dir}/ has no Parquet files directly in it: not an upload")
                continue
            results[table_dir] = self.register_s3_sensor(
                table_dir, f"{s3_prefix}/{table_dir}/",
            )

        return require_rows(
            results, s3_base, "Upload them first (python -m nvidia_ingestion.nvidia_runner upload-s3), "
            "or pass the prefix they are under with --s3-prefix.")


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def run_nfs_registration(
    config: Optional[NvidiaPipelineConfig] = None,
    tracker: Optional[BenchmarkTracker] = None,
) -> Dict[str, int]:
    """Register all Bronze tables from extracted NFS directories."""
    if config is None:
        config = NvidiaPipelineConfig()
    spark = build_spark_session(config, app_name="nvidia-register-nfs")
    try:
        create_namespaces(spark, config)
        reg = BronzeRegistrar(spark, config, tracker=tracker)
        results = reg.register_all_nfs()
        check_catalog(spark, config)
        return results
    finally:
        spark.stop()


def run_fuse_registration(
    config: Optional[NvidiaPipelineConfig] = None,
    tracker: Optional[BenchmarkTracker] = None,
    fuse_root: str = DEFAULT_FUSE_ROOT,
) -> Dict[str, int]:
    if config is None:
        config = NvidiaPipelineConfig()
    spark = build_spark_session(config, app_name="nvidia-register-fuse")
    try:
        create_namespaces(spark, config)
        reg = BronzeRegistrar(spark, config, tracker=tracker)
        results = reg.register_all_fuse(fuse_root=fuse_root)
        check_catalog(spark, config)
        return results
    finally:
        spark.stop()


def run_s3_registration(
    config: Optional[NvidiaPipelineConfig] = None,
    tracker: Optional[BenchmarkTracker] = None,
    s3_prefix: str = "nvidia_bronze",
) -> Dict[str, int]:
    if config is None:
        config = NvidiaPipelineConfig()
    spark = build_spark_session(config, app_name="nvidia-register-s3")
    try:
        create_namespaces(spark, config)
        reg = BronzeRegistrar(spark, config, tracker=tracker)
        results = reg.register_all_s3(s3_prefix=s3_prefix)
        check_catalog(spark, config)
        return results
    finally:
        spark.stop()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Zero-copy Bronze registration via Iceberg add_files()"
    )
    parser.add_argument(
        "mode", choices=["nfs", "fuse", "s3"],
        help="Registration source: nfs (extracted dirs), fuse (FUSE-mounted zips), or s3 (MinIO)"
    )
    parser.add_argument("--max-chunks", type=int, default=0)
    parser.add_argument("--fuse-root", default=DEFAULT_FUSE_ROOT,
                        help="where the zip archives are mounted (default: NVIDIA_FUSE_ROOT, "
                             "the same default as nvidia_ingestion.fuse_mount)")
    parser.add_argument("--s3-prefix", default="nvidia_bronze")
    args = parser.parse_args()

    cfg = NvidiaPipelineConfig()
    if args.max_chunks:
        cfg.nvidia.max_zip_chunks = args.max_chunks

    tracker = BenchmarkTracker(f"nvidia-register-{args.mode}")

    if args.mode == "nfs":
        results = run_nfs_registration(cfg, tracker)
    elif args.mode == "fuse":
        results = run_fuse_registration(cfg, tracker, fuse_root=args.fuse_root)
    else:
        results = run_s3_registration(cfg, tracker, s3_prefix=args.s3_prefix)

    tracker.print_summary()
    tracker.flush()

    print(f"\n{'=' * 60}")
    print(f"BRONZE REGISTRATION SUMMARY ({args.mode.upper()})")
    print(f"{'=' * 60}")
    for table, count in results.items():
        status = "+" if count > 0 else "-"
        print(f"  {status} {table}: {count} rows")


if __name__ == "__main__":
    main()
