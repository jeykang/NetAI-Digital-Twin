"""
Silver Layer Transformations for Nvidia PhysicalAI dataset.

Two modes are supported, controlled by ``NvidiaConfig.silver_mode``:

**inplace** (opt-in)
    Reads the chunked zip archives on the decimated subset, enriches every
    Parquet inside with ``clip_id`` (derived from the filename UUID) and
    ``sensor_name`` (for radar tables), writes the enriched Parquets back to
    disk as a directory of plain ``.parquet`` files, and removes the original
    zip.  After this step the files on disk *are* the Silver data — no
    Iceberg views or tables are needed, and downstream Bronze registration
    via ``add_files()`` will pick up the enriched columns automatically.
    Files of withdrawn clips are not unpacked, and a zip with files of clips
    that only the audit's list names is kept, as in ``extract_zips.sh``.

**view** (default)
    Creates zero-copy SQL views over Bronze tables.  No data is duplicated;
    each Silver view is a thin ``CREATE OR REPLACE VIEW`` that adds clip_id
    at query time via ``input_file_name()`` and a UUID regex.
"""

import errno
import io
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
import zipfile
from typing import Dict, List, Optional

import pyarrow as pa
import pyarrow.parquet as pq
from pyspark.sql import SparkSession

from .benchmark import BenchmarkTracker
from .build_gold import named_columns, stores_clip_id
from .config import NvidiaPipelineConfig, build_spark_session, create_namespaces
from .trino_views import warn_of_misnamed_views
from .withdrawn import tracked_withdrawn, withdrawn_clip_ids

log = logging.getLogger("nvidia.silver")

# UUID regex for extracting clip_id from filenames (view mode)
_CLIP_ID_EXPR = (
    "regexp_extract(input_file_name(), "
    "'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', 1)"
)


# ---------------------------------------------------------------------------
# In-place Silver transformer
# ---------------------------------------------------------------------------

def _clip_id_from_filename(name: str) -> str:
    """Extract clip UUID from e.g. '25cd4769-…-bf2c5deb6124.egomotion.parquet'."""
    return name.split(".")[0]


class InplaceSilverTransformer:
    """Enrich Parquet files on disk — adds ``clip_id`` and ``sensor_name``
    directly into the data files, replacing the original zip archives with
    directories of enriched Parquets.

    After this runs, every sensor Parquet on the subset has ``clip_id`` baked
    in, so downstream Iceberg registration (Bronze ``add_files()``) and Gold
    joins work without runtime derivation.
    """

    # Sensor directories inside the subset that contain zipped parquets.
    _SENSOR_DIRS = {
        "labels/egomotion": {"add_clip_id": True},
        "lidar/lidar_top_360fov": {"add_clip_id": True},
    }
    # Radar sensors — also get sensor_name.
    _RADAR_SENSORS = [
        "radar_corner_front_left_srr_0",
        "radar_corner_front_left_srr_3",
        "radar_corner_front_right_srr_0",
        "radar_corner_front_right_srr_3",
        "radar_corner_rear_left_srr_0",
        "radar_corner_rear_left_srr_3",
        "radar_corner_rear_right_srr_0",
        "radar_corner_rear_right_srr_3",
        "radar_front_center_imaging_lrr_1",
        "radar_front_center_mrr_2",
        "radar_front_center_srr_0",
        "radar_rear_left_mrr_2",
        "radar_rear_left_srr_0",
        "radar_rear_right_mrr_2",
        "radar_rear_right_srr_0",
        "radar_side_left_srr_0",
        "radar_side_left_srr_3",
        "radar_side_right_srr_0",
        "radar_side_right_srr_3",
    ]
    # Camera sensors — extract timestamps + blurred_boxes parquets.
    _CAMERA_SENSORS = [
        "camera_cross_left_120fov",
        "camera_cross_right_120fov",
        "camera_front_tele_30fov",
        "camera_front_wide_120fov",
        "camera_rear_left_70fov",
        "camera_rear_right_70fov",
        "camera_rear_tele_30fov",
    ]

    def __init__(self, source_path: str,
                 tracker: Optional[BenchmarkTracker] = None):
        self.src = source_path
        self.tracker = tracker
        self.withdrawn = withdrawn_clip_ids(source_path)
        self.in_doubt = self.withdrawn - set(tracked_withdrawn())

    # -- helpers ------------------------------------------------------------

    def _enrich_zip(self, archive: Path, target: Path, add_clip_id: bool,
                    sensor_name: Optional[str], suffixes: tuple[str, ...]) -> Dict[str, int]:
        """Publish a complete chunk before releasing its archive."""
        counts = dict.fromkeys(suffixes, 0)
        left_out = set()
        with tempfile.TemporaryDirectory(prefix=".silver-", dir=target.parent) as tmp:
            staged = Path(tmp) / "chunk"
            staged.mkdir()
            try:
                reader = archive.open("rb")
            except FileNotFoundError:
                # Another invocation may already have published and released this ZIP.
                if target.is_dir() and not target.is_symlink():
                    return counts
                raise
            with reader, zipfile.ZipFile(reader) as source:
                original = os.fstat(reader.fileno())
                for member in source.infolist():
                    name = Path(member.filename)
                    if name.is_absolute() or ".." in name.parts:
                        raise ValueError(f"Invalid chunk member: {member.filename!r}")
                    if member.is_dir():
                        continue
                    if _clip_id_from_filename(name.name) in self.withdrawn:
                        left_out.add(_clip_id_from_filename(name.name))
                        continue
                    dest = staged / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    suffix = next((s for s in suffixes if name.name.endswith(s)), None)
                    with source.open(member) as data:
                        if suffix is None:
                            with dest.open("wb") as output:
                                shutil.copyfileobj(data, output)
                            continue
                        table = pq.read_table(io.BytesIO(data.read()))
                    if add_clip_id and "clip_id" not in table.column_names:
                        clip = _clip_id_from_filename(name.name)
                        table = table.append_column("clip_id", pa.array([clip] * table.num_rows, type=pa.string()))
                    if sensor_name and "sensor_name" not in table.column_names:
                        table = table.append_column("sensor_name", pa.array([sensor_name] * table.num_rows, type=pa.string()))
                    pq.write_table(table, dest)
                    counts[suffix] += 1

            if not target.exists() and not target.is_symlink():
                try:
                    staged.rename(target)
                except OSError as exc:
                    if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                        raise
            if staged.exists():
                # Repair partial output without deleting unrelated files. Replacing a
                # file symlink replaces the link itself; never follow a directory link.
                if target.is_symlink() or not target.is_dir():
                    raise ValueError(f"Expected a real chunk directory: {target}")
                for parent, dirs, files in os.walk(staged):
                    destination = target / Path(parent).relative_to(staged)
                    for name in dirs:
                        child = destination / name
                        if child.is_symlink():
                            raise ValueError(f"Unexpected directory symlink: {child}")
                        child.mkdir(exist_ok=True)
                    for name in files:
                        (Path(parent) / name).replace(destination / name)
        if left_out:
            print(f"  {archive.name}: left out the files of {len(left_out)} withdrawn clips")
        if left_out & self.in_doubt and os.environ.get("EXTRACT_TRUST_AUDIT") != "1":
            print(f"  [KEPT] {archive}: only the audit's list names some of these clips")
            return counts
        try:
            current = archive.stat()
        except FileNotFoundError:
            return counts
        if os.path.samestat(original, current) and original.st_mtime_ns == current.st_mtime_ns:
            archive.unlink(missing_ok=True)
        return counts

    def _process_sensor_dir(self, rel_dir: str, add_clip_id: bool = True,
                            sensor_name: Optional[str] = None,
                            suffixes: tuple[str, ...] = (".parquet",)) -> Dict[str, int]:
        directory = Path(self.src) / rel_dir
        archives = sorted(directory.glob("*.zip"))
        totals = dict.fromkeys(suffixes, 0)
        for archive in archives:
            counts = self._enrich_zip(archive, archive.with_suffix(""), add_clip_id,
                                      sensor_name, suffixes)
            for suffix, count in counts.items():
                totals[suffix] += count
        return {**totals, "files": sum(totals.values()), "zips": len(archives)}

    # -- orchestrator -------------------------------------------------------

    def transform_all(self) -> Dict[str, int]:
        """Run in-place enrichment across all sensor types.

        Returns a dict of ``sensor_dir → files_written``.
        """
        results: Dict[str, int] = {}

        # Egomotion + LiDAR
        for rel_dir, opts in self._SENSOR_DIRS.items():
            label = rel_dir.split("/")[-1]
            print(f"[SILVER inplace] {label}")
            if self.tracker:
                self.tracker.begin("silver", label)
            stats = self._process_sensor_dir(
                rel_dir, add_clip_id=opts["add_clip_id"],
            )
            results[label] = stats["files"]
            if self.tracker:
                self.tracker.end(rows_in=stats["files"], rows_out=stats["files"])
            print(f"  enriched {stats['files']} files from {stats['zips']} zips")

        # Radar
        for sensor in self._RADAR_SENSORS:
            rel_dir = f"radar/{sensor}"
            sensor_name = sensor.replace("radar_", "", 1)
            print(f"[SILVER inplace] {sensor}")
            if self.tracker:
                self.tracker.begin("silver", sensor)
            stats = self._process_sensor_dir(
                rel_dir, add_clip_id=True, sensor_name=sensor_name,
            )
            results[sensor] = stats["files"]
            if self.tracker:
                self.tracker.end(rows_in=stats["files"], rows_out=stats["files"])
            print(f"  enriched {stats['files']} files from {stats['zips']} zips")

        # Both metadata types share a ZIP with the video. Process the archive once.
        camera_suffixes = (".timestamps.parquet", ".blurred_boxes.parquet")
        for sensor in self._CAMERA_SENSORS:
            stats = self._process_sensor_dir(f"camera/{sensor}", suffixes=camera_suffixes)
            for suffix, label in zip(camera_suffixes, ("ts", "blur")):
                table = f"cam_{sensor}_{label}"
                results[table] = stats[suffix]
                if self.tracker:
                    self.tracker.begin("silver", table)
                    self.tracker.end(rows_in=stats[suffix], rows_out=stats[suffix])

        # Calibration parquets are bare (no zips, no clip_id needed) — skip.
        # Metadata parquets (clip_index, data_collection, sensor_presence)
        # already have clip_id — skip.

        return results


# ---------------------------------------------------------------------------
# View-based Silver transformer  (legacy)
# ---------------------------------------------------------------------------

class NvidiaSilverTransformer:
    """
    Creates zero-copy Silver **views** over Nvidia Bronze tables.

    No data is duplicated.  Each Silver view is a SQL alias that provides
    consistent naming, sensor_name tagging (radar), clip_id derivation
    (for zero-copy Bronze tables), and a uniform query surface for the
    Gold builder.  Only Iceberg catalog metadata is stored.
    """

    # Tables whose source Parquets already contain clip_id
    _HAS_CLIP_ID = {"clip_index", "data_collection", "sensor_presence"}

    # Calibration tables — no clip_id needed (per-sensor, not per-clip)
    _NO_CLIP_ID = {"camera_intrinsics", "sensor_extrinsics", "vehicle_dimensions"}

    def __init__(self, spark: SparkSession, config: NvidiaPipelineConfig,
                 tracker: Optional[BenchmarkTracker] = None):
        self.spark = spark
        self.config = config
        self.cat = config.spark_catalog_name
        self.bronze_ns = config.nvidia.namespace_bronze
        self.silver_ns = config.nvidia.namespace_silver
        self.tracker = tracker

    def _bronze(self, t: str) -> str:
        return f"{self.cat}.{self.bronze_ns}.{t}"

    def _columns(self, table: str) -> str:
        """The columns of a Bronze table by name. With SELECT *, a table that is registered
        again with one more column put the values of that column under clip_id."""
        return named_columns(self.spark, self._bronze(table), "b")

    def _silver(self, t: str) -> str:
        return f"{self.cat}.{self.silver_ns}.{t}"

    def _create_view(self, silver_name: str, sql: str) -> int:
        """Execute a CREATE OR REPLACE VIEW and return the row count."""
        self.spark.sql(sql)
        return self.spark.table(self._silver(silver_name)).count()

    def _needs_clip_id(self, table: str) -> bool:
        if table in self._HAS_CLIP_ID or table in self._NO_CLIP_ID:
            return False
        return not stores_clip_id(self.spark, self._bronze(table))

    # -- per-table transforms ------------------------------------------------

    def _transform_passthrough(self, table: str) -> int:
        if self.tracker:
            self.tracker.begin("silver", table)
        sql = (
            f"CREATE OR REPLACE VIEW {self._silver(table)} "
            f"AS SELECT {self._columns(table)} FROM {self._bronze(table)} b"
        )
        rows_out = self._create_view(table, sql)
        if self.tracker:
            self.tracker.end(rows_in=rows_out, rows_out=rows_out)
        print(f"  [VIEW] {self._silver(table)}: {rows_out} rows")
        return rows_out

    def _transform_with_clip_id(self, table: str) -> int:
        if self.tracker:
            self.tracker.begin("silver", table)
        sql = (
            f"CREATE OR REPLACE VIEW {self._silver(table)} "
            f"AS SELECT {self._columns(table)}, {_CLIP_ID_EXPR} AS clip_id "
            f"FROM {self._bronze(table)} b"
        )
        rows_out = self._create_view(table, sql)
        if self.tracker:
            self.tracker.end(rows_in=rows_out, rows_out=rows_out)
        print(f"  [VIEW] {self._silver(table)}: {rows_out} rows (+ clip_id)")
        return rows_out

    def _transform_auto(self, table: str) -> int:
        if self._needs_clip_id(table):
            return self._transform_with_clip_id(table)
        return self._transform_passthrough(table)

    def _transform_radar(self, table: str) -> int:
        if self.tracker:
            self.tracker.begin("silver", table)
        sensor_name = table.replace("radar_", "", 1)

        if self._needs_clip_id(table):
            sql = (
                f"CREATE OR REPLACE VIEW {self._silver(table)} "
                f"AS SELECT {self._columns(table)}, '{sensor_name}' AS sensor_name, "
                f"{_CLIP_ID_EXPR} AS clip_id "
                f"FROM {self._bronze(table)} b"
            )
        else:
            sql = (
                f"CREATE OR REPLACE VIEW {self._silver(table)} "
                f"AS SELECT {self._columns(table)}, '{sensor_name}' AS sensor_name "
                f"FROM {self._bronze(table)} b"
            )

        rows_out = self._create_view(table, sql)
        if self.tracker:
            self.tracker.end(rows_in=rows_out, rows_out=rows_out)
        print(f"  [VIEW] {self._silver(table)}: {rows_out} rows")
        return rows_out

    def _transform_camera_meta(self, table: str) -> int:
        return self._transform_auto(table)

    # -- orchestrator --------------------------------------------------------

    def transform_all(self) -> Dict[str, int]:
        """Create the view of every raw Bronze table. Returns its rows, -1 for a view that
        failed, and 0 for a table that Bronze does not have: not every dataset has every file."""
        namespace = f"{self.cat}.{self.bronze_ns}"
        present = [r[1] for r in self.spark.sql(f"SHOW TABLES IN {namespace}").collect()]
        lidar_tbl = ("lidar_decoded"
                      if self.config.nvidia.lidar_mode == "decoded"
                      else "lidar")
        steps = {t: self._transform_auto for t in [
            "clip_index", "data_collection", "sensor_presence",
            "camera_intrinsics", "sensor_extrinsics",
            "vehicle_dimensions", "egomotion", lidar_tbl]}
        steps.update({t: self._transform_radar for t in sorted(present) if t.startswith("radar_")})
        steps.update({t: self._transform_camera_meta for t in sorted(present) if t.startswith("cam_")})
        if not set(steps).intersection(present):
            raise RuntimeError(f"no raw sensor or metadata table in {namespace}: fill Bronze first")

        results: Dict[str, int] = {}
        for table, transform in steps.items():
            print(f"[SILVER] {table}")
            if table not in present:
                print(f"  [SKIP] {self._bronze(table)} does not exist")
                results[table] = 0
                continue
            try:
                results[table] = transform(table)
            except Exception as e:
                print(f"  [ERROR] {table}: {e}")
                results[table] = -1
        return results


# ---------------------------------------------------------------------------
# Entry point (dispatches based on silver_mode)
# ---------------------------------------------------------------------------

def run_silver_transformation(
    config: Optional[NvidiaPipelineConfig] = None,
    tracker: Optional[BenchmarkTracker] = None,
) -> Dict[str, int]:
    if config is None:
        config = NvidiaPipelineConfig()

    mode = config.nvidia.silver_mode

    if mode == "inplace":
        transformer = InplaceSilverTransformer(
            source_path=config.nvidia.source_path,
            tracker=tracker,
        )
        return transformer.transform_all()

    # Legacy view mode — needs Spark
    spark = build_spark_session(config, app_name="nvidia-silver")
    try:
        create_namespaces(spark, config)
        transformer = NvidiaSilverTransformer(spark, config, tracker=tracker)
        results = transformer.transform_all()
        warn_of_misnamed_views(spark, config, silver=False)
        return results
    finally:
        spark.stop()


if __name__ == "__main__":
    tracker = BenchmarkTracker("nvidia-silver")
    results = run_silver_transformation(tracker=tracker)
    tracker.print_summary()
    tracker.flush()

    print("\n" + "=" * 60)
    print("NVIDIA SILVER TRANSFORMATION SUMMARY")
    print("=" * 60)
    for table, count in results.items():
        status = "+" if count >= 0 else "-"
        print(f"  {status} {table}: {count} files")
    if min(results.values()) < 0:
        sys.exit(1)
