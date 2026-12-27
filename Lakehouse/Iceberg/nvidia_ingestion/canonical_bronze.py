"""Canonical-schema Bronze builder.

Reshapes the 41 zero-copy Bronze tables into 16 canonical tables matching
`kaist_schema_v2.dbml`. Run via the bottom main() or `run_canonical_build()`.

Source tables (existing Bronze, will be dropped at end):
    clip_index, data_collection, sensor_presence,
    camera_intrinsics, sensor_extrinsics, vehicle_dimensions,
    egomotion, lidar,
    radar_radar_<19 sensors>,
    cam_<7 sensors>_ts, cam_<7 sensors>_blur

Canonical tables (written to iceberg.nvidia_bronze.<TableName>):
    Session, Clip, Episode, Frame,
    Calibration, Camera, Lidar, Radar, CanBus,
    HDMap,
    Session_EgoMotion, Category, DynamicObject, Occupancy, Motion, EgoMotion

Clip has two columns that the schema lacks, country and hour_of_day: Gold needs them to tell
how dark a clip is. Any other dataset gets the same tables from its adapter
(common_tables.py, load_common_tables.py).

Strategy notes:
- clip_id is missing on sensor parquets — extracted from filename via
  regexp_extract(input_file_name(), UUID_RE, 1).
- frame_id is per-(clip_id, sensor_timestamp) hash — substr(sha2(...), 0, 16).
- session_id is one per chunk (340 sessions).
- Empty tables get the schema only; `.using('iceberg').createOrReplace()`
  with a 0-row DataFrame.
- Old tables are dropped only after all 16 canonical tables are built and
  row-counted, so a failure mid-build leaves both old and new tables in
  place rather than losing data.
"""
from __future__ import annotations

import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import (
    ArrayType, BooleanType, IntegerType, LongType, StringType, StructField, StructType,
)

from .catalog_errors import is_absent
from .register_bronze import check_catalog
from .table_updates import ensure_table, replace_groups
from .config import NvidiaPipelineConfig, build_spark_session, create_namespaces


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

UUID_RE = r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\."

CAMERA_SENSORS = [
    "camera_cross_left_120fov",
    "camera_cross_right_120fov",
    "camera_front_tele_30fov",
    "camera_front_wide_120fov",
    "camera_rear_left_70fov",
    "camera_rear_right_70fov",
    "camera_rear_tele_30fov",
]

RADAR_SENSORS = [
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

CANONICAL_TABLES = [
    "Session", "Clip", "Episode", "Frame",
    "Calibration", "Camera", "Lidar", "Radar", "CanBus",
    "HDMap",
    "Session_EgoMotion", "Category", "DynamicObject", "Occupancy", "Motion", "EgoMotion",
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _frame_id(clip_id_col, ts_col):
    """sha256(clip_id + ":" + cast(ts as string)) truncated to 16 hex chars."""
    return F.substring(F.sha2(F.concat_ws(":", clip_id_col, ts_col.cast("string")), 256), 1, 16)


def _clip_id_from_path(path_col):
    """UUID extracted from a parquet filename column."""
    return F.regexp_extract(path_col, UUID_RE, 1)


def _session_id(chunk_col):
    """Stable session id per chunk: 'session_chunk_0042'."""
    return F.concat(F.lit("session_chunk_"), F.lpad(chunk_col.cast("string"), 4, "0"))


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------

class CanonicalBronzeBuilder:
    def __init__(self, spark: SparkSession, cfg: NvidiaPipelineConfig,
                 tracker=None, limit_clips: int = 0, raw_namespace: Optional[str] = None):
        self.spark = spark
        self.cfg = cfg
        self.tracker = tracker
        self.limit_clips = limit_clips
        self.cat = cfg.spark_catalog_name
        self.ns = cfg.nvidia.namespace_bronze
        self.raw_ns = self.ns if raw_namespace is None else raw_namespace

    def _raw(self, name: str) -> str:
        return f"{self.cat}.{self.raw_ns}.{name}"

    def _full(self, name: str) -> str:
        return f"{self.cat}.{self.ns}.{name}"

    def _raw_sensor(self, name: str) -> Optional[DataFrame]:
        """The raw table of one sensor, or None when that sensor was never registered.

        Any other failure is raised. Leaving a sensor out because the catalog did not
        answer would write a table that looks complete and lacks that sensor's rows.
        """
        full = self._raw(name)
        try:
            return self.spark.table(full)
        except Exception as e:
            if not is_absent(e, full):
                raise
            print(f"  [SKIP] {full}: {str(e)[:80]}", flush=True)
            return None

    def _write(self, df: DataFrame, table: str) -> int:
        """createOrReplace via writeTo, then count."""
        full = self._full(table)
        df.writeTo(full).using("iceberg").tableProperty(
            "format-version", "2"
        ).createOrReplace()
        n = self.spark.table(full).count()
        return n

    def _begin(self, step: str, table: str = ""):
        if self.tracker:
            self.tracker.begin(step, table)
        return time.perf_counter()

    def _end(self, t0: float, table: str, rows: int):
        wall = time.perf_counter() - t0
        if self.tracker:
            self.tracker.end(rows_out=rows)
        print(f"  [DONE] {self._full(table)}: {rows:,} rows in {wall:.1f}s", flush=True)
        return wall

    # ----- per-table builders --------------------------------------------------

    def build_session(self) -> int:
        """340 rows: one per chunk, with clip_id_list as JSON-encoded array."""
        t0 = self._begin("canonical-session", "Session")
        clip_index = self.spark.table(self._raw("clip_index"))
        df = (
            clip_index
            .groupBy("chunk")
            .agg(F.collect_list("clip_id").alias("clip_id_arr"))
            .select(
                _session_id(F.col("chunk")).alias("session_id"),
                F.concat(F.lit("chunk_"), F.lpad(F.col("chunk").cast("string"), 4, "0")).alias("session_name"),
                F.to_json(F.col("clip_id_arr")).alias("clip_id_list"),
            )
        )
        n = self._write(df, "Session")
        self._end(t0, "Session", n)
        return n

    def build_clip(self) -> int:
        """310,895 rows: clip_index ⨝ data_collection."""
        t0 = self._begin("canonical-clip", "Clip")
        clip_index = self.spark.table(self._raw("clip_index"))
        data_coll = self.spark.table(self._raw("data_collection"))
        joined = clip_index.alias("ci").join(
            data_coll.alias("dc"), on="clip_id", how="left"
        )
        # clip_idx via row_number within chunk; deterministic by clip_id
        from pyspark.sql.window import Window
        win = Window.partitionBy("chunk").orderBy("clip_id")
        df = (
            joined
            .withColumn("clip_idx", F.row_number().over(win))
            .select(
                F.col("clip_id"),
                _session_id(F.col("ci.chunk")).alias("session_id"),
                F.col("clip_idx"),
                F.lit(None).cast(StringType()).alias("frame_id_list"),
                # Best-effort date: month-only sentinel year
                F.when(F.col("dc.month").isNotNull(),
                       F.concat(F.lit("XXXX-"),
                                F.lpad(F.col("dc.month").cast("string"), 2, "0"),
                                F.lit("-01"))
                ).otherwise(F.lit(None).cast(StringType())).alias("date"),
                F.col("dc.country").alias("city"),
                F.lit(None).cast(StringType()).alias("site"),
                # With the month above, all that Gold needs to tell how dark it was
                F.col("dc.country").alias("country"),
                F.col("dc.hour_of_day").cast(IntegerType()).alias("hour_of_day"),
            )
        )
        if self.limit_clips:
            df = df.limit(self.limit_clips)
        n = self._write(df, "Clip")
        self._end(t0, "Clip", n)
        return n

    def build_calibration(self) -> int:
        """Per (clip_id, sensor_name): extrinsics + camera_intrinsics merged."""
        t0 = self._begin("canonical-calibration", "Calibration")
        cam_int = self.spark.table(self._raw("camera_intrinsics"))
        sen_ext = self.spark.table(self._raw("sensor_extrinsics"))
        veh_dim = self.spark.table(self._raw("vehicle_dimensions"))

        # camera_intrinsics → JSON of all intrinsic params
        cam_int_j = cam_int.select(
            F.col("clip_id"),
            F.col("camera_name").alias("sensor_name"),
            F.to_json(F.struct(
                "width", "height", "cx", "cy",
                "bw_poly_0", "bw_poly_1", "bw_poly_2", "bw_poly_3", "bw_poly_4",
                "fw_poly_0", "fw_poly_1", "fw_poly_2", "fw_poly_3", "fw_poly_4",
            )).alias("camera_intrinsics"),
        )
        sen_ext_j = sen_ext.select(
            F.col("clip_id"),
            F.col("sensor_name"),
            F.to_json(F.struct("qx", "qy", "qz", "qw", "x", "y", "z")).alias("extrinsics"),
        )
        veh_dim_j = veh_dim.select(
            F.col("clip_id"),
            F.lit("vehicle").alias("sensor_name"),
            F.to_json(F.struct(
                "length", "width", "height",
                "rear_axle_to_bbox_center", "wheelbase", "track_width",
            )).alias("extrinsics"),
            F.lit(None).cast(StringType()).alias("camera_intrinsics"),
        )

        # Merge sensor_extrinsics + camera_intrinsics on (clip_id, sensor_name)
        merged = sen_ext_j.join(cam_int_j, on=["clip_id", "sensor_name"], how="full_outer")
        merged = merged.select(
            "clip_id", "sensor_name", "extrinsics", "camera_intrinsics"
        )

        df = merged.unionByName(veh_dim_j)
        n = self._write(df, "Calibration")
        self._end(t0, "Calibration", n)
        return n

    def build_camera(self) -> int:
        """Union 7 cam_<sensor>_ts tables, derive clip_id+camera_name+frame_id.

        filename is reconstructed from (clip_id, original chunk). The chunk comes
        from clip_index: input_file_name() on a cam_*_ts table registered through
        the old symlink staging pointed at chunk numbers that don't match the real
        data layout. A clip that clip_index does not list (its files outlived its
        removal upstream) has no chunk there, so for those rows only the chunk
        directory of the timestamp file itself is used; without either, filename
        stays NULL rather than naming a path that was never checked.

        In fuse mode the timestamp file of a chunk that is still zipped lies in the
        mounted archive, <mount>/camera/<sensor>/<sensor>.chunk_NNNN.zip/, and the
        video beside it. There is no extracted chunk directory under source_path to
        point at, so those rows name the video in the mounted archive.
        """
        t0 = self._begin("canonical-camera", "Camera")
        clip_index = self.spark.table(self._raw("clip_index")).select("clip_id", "chunk")
        src_root = self.cfg.nvidia.source_path
        parts: List[DataFrame] = []
        for sensor in CAMERA_SENSORS:
            src = self._raw_sensor(f"cam_{sensor}_ts")
            if src is None:
                continue
            clip_col = _clip_id_from_path(F.input_file_name())
            path_chunk = F.regexp_extract(F.input_file_name(), r"chunk_(\d+)", 1)
            archive = F.regexp_extract(F.input_file_name(), r"^file:/*(/.*\.zip)/[^/]+$", 1)
            df = (
                src.select(
                    clip_col.alias("clip_id"),
                    _frame_id(clip_col, F.col("timestamp")).alias("frame_id"),
                    F.col("timestamp").alias("system_timestamp"),
                    F.col("timestamp").alias("sensor_timestamp"),
                    F.lit(sensor).alias("camera_name"),
                    F.when(path_chunk != "", path_chunk.cast("long")).alias("path_chunk"),
                    F.when(archive != "", archive).alias("archive"),
                ).filter(F.col("clip_id") != "")
            )
            chunk = F.coalesce(F.col("chunk").cast("long"), F.col("path_chunk"))
            chunk_dir = F.concat(
                F.lit(f"{src_root}/camera/{sensor}/{sensor}.chunk_"),
                F.lpad(chunk.cast("string"), 4, "0"),
            )
            df = (
                df.join(clip_index, on="clip_id", how="left")
                .select(
                    "clip_id", "frame_id", "system_timestamp",
                    "sensor_timestamp", "camera_name",
                    F.concat(
                        F.lit("file:"),
                        F.coalesce(F.col("archive"), chunk_dir),
                        F.lit("/"),
                        F.col("clip_id"),
                        F.lit(f".{sensor}.mp4"),
                    ).alias("filename"),
                )
            )
            parts.append(df)
        if not parts:
            raise RuntimeError(f"no raw camera table ({self._raw('cam_<sensor>_ts')}): register the "
                               f"camera archives first. Without them every clip would lack its cameras.")
        df = parts[0]
        for p in parts[1:]:
            df = df.unionByName(p)
        n = self._write(df, "Camera")
        self._end(t0, "Camera", n)
        return n

    def build_lidar(self) -> int:
        """6.16M rows from lidar table; clip_id from filename."""
        t0 = self._begin("canonical-lidar", "Lidar")
        src = self.spark.table(self._raw("lidar"))
        path = F.input_file_name()
        df = src.select(
            _clip_id_from_path(path).alias("clip_id"),
            _frame_id(_clip_id_from_path(path), F.col("spin_start_timestamp")).alias("frame_id"),
            F.col("spin_end_timestamp").alias("system_timestamp"),
            F.col("spin_start_timestamp").alias("sensor_timestamp"),
            path.alias("filename"),
        ).filter(F.col("clip_id") != "")
        n = self._write(df, "Lidar")
        self._end(t0, "Lidar", n)
        return n

    def build_radar(self) -> int:
        """Union 19 radar tables. Per-row metadata only — no payload columns.

        Note: source radar tables have a UINT_8 column (Open Issue #10) that
        breaks payload reads. This SELECT only references timestamp,
        sensor_timestamp, and input_file_name — all should be projection-pruned
        by Iceberg. If this fails, the canonical Radar table is left empty.
        """
        t0 = self._begin("canonical-radar", "Radar")
        parts: List[DataFrame] = []
        for sensor in RADAR_SENSORS:
            src = self._raw_sensor(f"radar_{sensor}")
            if src is None:
                continue
            path = F.input_file_name()
            df = src.select(
                _clip_id_from_path(path).alias("clip_id"),
                _frame_id(_clip_id_from_path(path), F.col("sensor_timestamp")).alias("frame_id"),
                F.col("timestamp").alias("system_timestamp"),
                F.col("sensor_timestamp"),
                F.lit(sensor).alias("radar_name"),
                path.alias("filename"),
            ).filter(F.col("clip_id") != "")
            parts.append(df)
        if not parts:
            return self._build_empty_with_schema("Radar", _radar_schema())
        df = parts[0]
        for p in parts[1:]:
            df = df.unionByName(p)
        n = self._write(df, "Radar")
        self._end(t0, "Radar", n)
        return n

    def build_egomotion(self) -> int:
        """Per-row egomotion with clip_id+session_id+frame_id derived."""
        t0 = self._begin("canonical-egomotion", "EgoMotion")
        src = self.spark.table(self._raw("egomotion"))
        clip_index = self.spark.table(self._raw("clip_index")).select("clip_id", "chunk")
        path = F.input_file_name()
        annotated = (
            src.select(
                _clip_id_from_path(path).alias("clip_id"),
                F.col("timestamp"),
                F.to_json(F.struct("x", "y", "z")).alias("translation"),
                F.to_json(F.struct("qx", "qy", "qz", "qw")).alias("rotation"),
            )
            .filter(F.col("clip_id") != "")
        )
        df = (
            annotated.alias("e")
            .join(clip_index.alias("c"), on="clip_id", how="left")
            .select(
                _session_id(F.col("c.chunk")).alias("session_id"),
                F.col("e.clip_id").alias("clip_id"),
                _frame_id(F.col("e.clip_id"), F.col("e.timestamp")).alias("frame_id"),
                F.col("translation"),
                F.col("rotation"),
            )
        )
        n = self._write(df, "EgoMotion")
        self._end(t0, "EgoMotion", n)
        return n

    def build_frame(self) -> int:
        """Distinct (clip_id, sensor_timestamp) across egomotion + lidar + cameras + radar.

        Per-source distinct first to minimize shuffle, then UNION + DISTINCT.
        """
        t0 = self._begin("canonical-frame", "Frame")

        # Egomotion
        ego = self.spark.table(self._raw("egomotion"))
        ego_path = F.input_file_name()
        ego_pairs = (ego.select(
            _clip_id_from_path(ego_path).alias("clip_id"),
            F.col("timestamp").alias("sensor_timestamp"),
        ).filter(F.col("clip_id") != "").distinct())

        # Lidar
        lid = self.spark.table(self._raw("lidar"))
        lid_pairs = (lid.select(
            _clip_id_from_path(F.input_file_name()).alias("clip_id"),
            F.col("spin_start_timestamp").alias("sensor_timestamp"),
        ).filter(F.col("clip_id") != "").distinct())

        # Cameras
        cam_pairs_list: List[DataFrame] = []
        for sensor in CAMERA_SENSORS:
            src = self._raw_sensor(f"cam_{sensor}_ts")
            if src is None:
                continue
            cam_pairs_list.append(src.select(
                _clip_id_from_path(F.input_file_name()).alias("clip_id"),
                F.col("timestamp").alias("sensor_timestamp"),
            ).filter(F.col("clip_id") != "").distinct())

        # Radar
        rad_pairs_list: List[DataFrame] = []
        for sensor in RADAR_SENSORS:
            src = self._raw_sensor(f"radar_{sensor}")
            if src is None:
                continue
            rad_pairs_list.append(src.select(
                _clip_id_from_path(F.input_file_name()).alias("clip_id"),
                F.col("sensor_timestamp"),
            ).filter(F.col("clip_id") != "").distinct())

        all_pairs = [ego_pairs, lid_pairs] + cam_pairs_list + rad_pairs_list
        unioned = all_pairs[0]
        for p in all_pairs[1:]:
            unioned = unioned.unionByName(p)
        unioned = unioned.distinct()

        # Per-clip frame_idx via row_number ordered by sensor_timestamp
        from pyspark.sql.window import Window
        win = Window.partitionBy("clip_id").orderBy("sensor_timestamp")
        df = unioned.select(
            _frame_id(F.col("clip_id"), F.col("sensor_timestamp")).alias("frame_id"),
            F.col("clip_id"),
            F.lit(None).cast(StringType()).alias("episode_id"),
            F.row_number().over(win).alias("frame_idx"),
            F.to_json(F.array(F.col("sensor_timestamp"))).alias("sensor_timestamps"),
        )
        n = self._write(df, "Frame")
        self._end(t0, "Frame", n)
        return n

    # ----- empty tables --------------------------------------------------------

    def build_empties(self) -> Dict[str, int]:
        results = {}
        for name, schema in [
            ("Episode", _episode_schema()),
            ("CanBus", _canbus_schema()),
            ("HDMap", _hdmap_schema()),
            ("Session_EgoMotion", _session_egomotion_schema()),
            ("Category", _category_schema()),
            ("Occupancy", _occupancy_schema()),
            ("Motion", _motion_schema()),
        ]:
            results[name] = self._build_empty_with_schema(name, schema)
        results["DynamicObject"] = self.build_dynamic_objects()
        return results

    def build_dynamic_objects(self) -> int:
        """Refresh supplied obstacle labels, retaining annotations for other clips.

        NVIDIA distributes per-clip Parquets inside per-chunk ZIPs. Expanded
        Parquets and files already in canonical form are also valid input. Hidden
        folders are not read: an extraction that is still running, or was stopped,
        keeps its incomplete files in one (.<chunk>.extracting).
        """
        root = Path(self.cfg.nvidia.source_path) / "labels" / "obstacle.offline"
        full = self._full("DynamicObject")
        ensure_table(self.spark, full, _dynamic_object_schema())

        def visible(path: Path) -> bool:
            return not any(part.startswith(".") for part in path.relative_to(root).parts)

        for archive_path in sorted(filter(visible, root.rglob("*.zip"))):
            if not archive_path.is_file():
                continue
            with tempfile.TemporaryDirectory(prefix="nvidia-labels-") as scratch:
                members = []
                with zipfile.ZipFile(archive_path) as archive:
                    for index, entry in enumerate(archive.infolist()):
                        if not entry.filename.endswith(".parquet"):
                            continue
                        # Only the basename is needed for clip identity. Keep
                        # each file in its own private directory.
                        dest = Path(scratch) / str(index) / Path(entry.filename).name
                        dest.parent.mkdir()
                        with archive.open(entry) as source, dest.open("wb") as out:
                            shutil.copyfileobj(source, out)
                        members.append(str(dest))
                if members:
                    self._refresh_object_files(full, members)
        expanded = sorted(str(path) for path in filter(visible, root.rglob("*.parquet")) if path.is_file())
        if expanded:
            self._refresh_object_files(full, expanded)
        return self.spark.table(full).count()

    def _refresh_object_files(self, table: str, paths: List[str]):
        data = self.spark.read.option("mergeSchema", "true").parquet(*paths)
        schema = _dynamic_object_schema()
        incoming = self.spark.createDataFrame([], schema)
        canonical = set(schema.names).issubset(data.columns)
        if canonical:
            incoming = data.filter(F.col("frame_id").isNotNull()).select(*schema.names)
        if "timestamp_us" in data.columns:
            clip_id = F.regexp_extract(F.col("_metadata.file_name"), r"^([^/]+)\.obstacle\.offline\.parquet$", 1)
            if "clip_id" in data.columns:
                clip_id = F.coalesce(F.col("clip_id"), clip_id)
            box = ["center_x", "center_y", "center_z", "size_x", "size_y", "size_z",
                   "orientation_x", "orientation_y", "orientation_z", "orientation_w"]
            raw = data.filter(F.col("timestamp_us").isNotNull()).select(
                clip_id.alias("clip_id"), _frame_id(clip_id, F.col("timestamp_us")).alias("frame_id"),
                F.to_json(F.array(*box)).alias("boxes_3d"), F.col("label_class").alias("category"))
            incoming = incoming.unionByName(raw)
        elif not canonical:
            raise ValueError("Unrecognized obstacle annotation schema")
        incoming = incoming.distinct().persist()
        try:
            if incoming.filter(F.col("clip_id").isNull() | (F.col("clip_id") == "")).take(1):
                raise ValueError("Obstacle annotations require a clip_id or a per-clip filename")
            replace_groups(self.spark, table, incoming, "clip_id", incoming.select("clip_id"))
        finally:
            incoming.unpersist()

    def _build_empty_with_schema(self, table: str, schema: StructType) -> int:
        t0 = self._begin(f"canonical-empty-{table.lower()}", table)
        full = self._full(table)
        ensure_table(self.spark, full, schema)
        n = self.spark.table(full).count()
        self._end(t0, table, n)
        return n

    # ----- orchestration -------------------------------------------------------

    def build_all(self) -> Dict[str, int]:
        results: Dict[str, int] = {}
        results["Session"] = self.build_session()
        results["Clip"] = self.build_clip()
        results["Calibration"] = self.build_calibration()
        results["Camera"] = self.build_camera()
        results["Lidar"] = self.build_lidar()
        results["Radar"] = self.build_radar()
        results["EgoMotion"] = self.build_egomotion()
        results["Frame"] = self.build_frame()
        results.update(self.build_empties())
        return results

    def drop_old_tables(self) -> List[str]:
        """Drop the 41 old tables. Only run after canonical build is verified.

        IMPORTANT: Uses plain DROP TABLE (no PURGE). The old tables were
        registered via add_files() pointing at NFS source parquets; PURGE
        would delete those source files. We only want to remove the Iceberg
        catalog entries.
        """
        old = ["clip_index", "data_collection", "sensor_presence",
               "camera_intrinsics", "sensor_extrinsics", "vehicle_dimensions",
               "egomotion", "lidar"]
        old += [f"radar_{s}" for s in RADAR_SENSORS]
        for s in CAMERA_SENSORS:
            old += [f"cam_{s}_ts", f"cam_{s}_blur"]
        dropped = []
        for t in old:
            full = self._raw(t)
            try:
                self.spark.sql(f"DROP TABLE IF EXISTS {full}")  # NO PURGE
                dropped.append(full)
            except Exception as e:
                print(f"  [DROP-FAIL] {full}: {e}")
        return dropped


# ---------------------------------------------------------------------------
# Schemas for empty tables
# ---------------------------------------------------------------------------

def _episode_schema():
    return StructType([
        StructField("episode_id", StringType(), False),
        StructField("from_clip_id", StringType(), True),
        StructField("to_clip_id", StringType(), True),
        StructField("frame_id_list", StringType(), True),
    ])

def _canbus_schema():
    return StructType([
        StructField("clip_id", StringType(), False),
        StructField("frame_id", StringType(), False),
        StructField("system_timestamp", LongType(), True),
        StructField("sensor_timestamp", LongType(), True),
        StructField("filename", StringType(), True),
    ])

def _hdmap_schema():
    return StructType([
        StructField("filename", StringType(), False),
        StructField("city", StringType(), True),
        StructField("site", StringType(), True),
    ])

def _session_egomotion_schema():
    return StructType([
        StructField("session_id", StringType(), False),
        StructField("translation", StringType(), True),
        StructField("rotation", StringType(), True),
        StructField("start", StringType(), True),
        StructField("goal", StringType(), True),
    ])

def _category_schema():
    return StructType([StructField("category", StringType(), False)])

def _dynamic_object_schema():
    return StructType([
        StructField("clip_id", StringType(), False),
        StructField("frame_id", StringType(), False),
        StructField("boxes_3d", StringType(), True),
        StructField("category", StringType(), True),
    ])

def _occupancy_schema():
    return StructType([
        StructField("clip_id", StringType(), False),
        StructField("frame_id", StringType(), False),
        StructField("category", StringType(), True),
    ])

def _motion_schema():
    return StructType([
        StructField("clip_id", StringType(), False),
        StructField("frame_id", StringType(), False),
    ])

def _radar_schema():
    return StructType([
        StructField("clip_id", StringType(), False),
        StructField("frame_id", StringType(), False),
        StructField("system_timestamp", LongType(), True),
        StructField("sensor_timestamp", LongType(), True),
        StructField("radar_name", StringType(), False),
        StructField("filename", StringType(), True),
    ])


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def run_canonical_build(
    config: Optional[NvidiaPipelineConfig] = None,
    tracker=None,
    drop_old: bool = False,
    limit_clips: int = 0,
    raw_namespace: Optional[str] = None,
) -> Dict[str, int]:
    if config is None:
        config = NvidiaPipelineConfig()
    spark = build_spark_session(config, app_name="nvidia-canonical-bronze")
    try:
        create_namespaces(spark, config)
        b = CanonicalBronzeBuilder(spark, config, tracker=tracker, limit_clips=limit_clips, raw_namespace=raw_namespace)
        results = b.build_all()
        if drop_old:
            print("\n[FINALIZE] dropping old Bronze tables ...", flush=True)
            dropped = b.drop_old_tables()
            print(f"  dropped {len(dropped)} old tables", flush=True)
        check_catalog(spark, config)
        return results
    finally:
        spark.stop()


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--drop-old", action="store_true",
                   help="After build, drop the 41 old Bronze tables")
    p.add_argument("--limit-clips", type=int, default=0,
                   help="Limit Clip table to N rows (testing)")
    args = p.parse_args()
    res = run_canonical_build(drop_old=args.drop_old, limit_clips=args.limit_clips)
    print("\n=== Canonical Bronze build summary ===")
    for k, v in res.items():
        print(f"  {k}: {v:,} rows")
