"""
Gold Layer Construction for Nvidia PhysicalAI dataset.

Produces pre-joined, ML-ready feature tables:

  lidar_with_ego
      LiDAR point-cloud data joined with ego-motion and calibration.
      Suitable for SLAM, localisation, and 3D object detection training.
      (Works with both Draco-blob and decoded lidar modes.)

  sensor_fusion_clip
      Per-clip denormalisation that brings together all sensor timestamps,
      ego-motion, calibration, and metadata in a single queryable table.
      One row per clip.

  radar_ego_fusion
      All radar returns for a clip joined with ego-motion and extrinsics,
      useful for radar-centric perception / tracking research.

Supports two modes:
  - "materialized": Writes physical Iceberg tables (default, faster queries)
  - "view": Creates SQL views only (zero storage overhead)
"""

import sys
from functools import reduce
from typing import Dict, List, Optional

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql.functions import (
    col,
    collect_list,
    count,
    first,
    lit,
    struct,
)

from kaist_ingestion.config import KAISTConfig, apply_ad_table_optimizations

from .benchmark import BenchmarkTracker
from .catalog_errors import is_absent
from .config import NvidiaPipelineConfig, build_spark_session, create_namespaces
from .trino_views import CatalogViews


def quoted(column: str) -> str:
    return "`" + column.replace("`", "``") + "`"


def named_columns(spark: SparkSession, table: str, alias: str) -> str:
    """The columns of *table* as `alias.column, ...`, for the SELECT of a stored view.

    An Iceberg view runs its text again on every read and gives the results its own
    column names by position. With SELECT * a layer below that was rebuilt in another
    column order would put the values under the wrong names, without an error.
    """
    return ", ".join(f"{alias}.{quoted(c)}" for c in spark.table(table).columns)


def stores_clip_id(spark: SparkSession, table: str) -> bool:
    """Whether a raw Bronze table holds the clip of its rows in a column. If not, Silver takes it
    from the names of the files. Raises RuntimeError for a column without a single clip."""
    bronze = spark.table(table)
    if "clip_id" not in bronze.columns:
        return False
    if bronze.where("clip_id IS NOT NULL").isEmpty() and not bronze.isEmpty():
        # A copying load adds the column at its beginning and fills it with its last step.
        raise RuntimeError(
            f"{table} has a clip_id column without a single value, as a load leaves it that was "
            f"killed. Load the table again (python -m nvidia_ingestion.nvidia_runner bronze) or "
            f"register its files again (python -m nvidia_ingestion.register_bronze nfs, or fuse)")
    return True


def radar_union_sql(spark: SparkSession, tables: Dict[str, str]) -> str:
    """UNION ALL over radar tables, given as {full table name: sensor name}.

    UNION ALL pairs columns by position, and radar tables are not all laid out alike:
    one loaded from the archives ends in clip_id, sensor_name, a registered one in
    sensor_name, clip_id, and a sensor may lack a column that the others have. So every
    SELECT names the same columns in the same order, with NULL for a column its sensor
    lacks and a cast where another sensor has a wider type.
    """
    frames = {table: spark.table(table) for table in tables}
    combined = reduce(
        lambda a, b: a.unionByName(b, allowMissingColumns=True),
        [frame if "sensor_name" in frame.columns
         else frame.withColumn("sensor_name", lit(tables[table]))
         for table, frame in frames.items()])

    selects = []
    for table, sensor in tables.items():
        own = {f.name.lower(): f.dataType for f in frames[table].schema}
        columns = []
        for field in combined.schema:
            name, dtype = quoted(field.name), field.dataType.simpleString()
            if field.name.lower() not in own:
                value = f"'{sensor}'" if field.name == "sensor_name" else f"CAST(NULL AS {dtype})"
            elif own[field.name.lower()] != field.dataType:
                value = f"CAST({name} AS {dtype})"
            else:
                value = name
            columns.append(f"{value} AS {name}")
        selects.append(f"SELECT {', '.join(columns)} FROM {table}")
    return " UNION ALL ".join(selects)


class NvidiaGoldBuilder:

    GOLD_SORT_CONFIG = {
        "lidar_with_ego": ["clip_id", "reference_timestamp"],
        "sensor_fusion_clip": ["split"],
        "radar_ego_fusion": ["clip_id", "timestamp"],
    }

    GOLD_METRICS_CONFIG = {
        "lidar_with_ego": ["clip_id", "reference_timestamp"],
        "sensor_fusion_clip": ["split"],
        "radar_ego_fusion": ["clip_id", "timestamp", "sensor_name"],
    }

    def __init__(self, spark: SparkSession, config: NvidiaPipelineConfig,
                 tracker: Optional[BenchmarkTracker] = None):
        self.spark = spark
        self.config = config
        self.cat = config.spark_catalog_name
        self.bronze_ns = config.nvidia.namespace_bronze
        self.silver_ns = config.nvidia.namespace_silver
        self.gold_ns = config.nvidia.namespace_gold
        self.tracker = tracker
        self.view_mode = config.nvidia.gold_mode == "view"
        self._views = CatalogViews(spark)
        self._opt_cfg = KAISTConfig(
            write_distribution_mode=config.nvidia.write_distribution_mode,
            snapshot_min_to_keep=config.nvidia.snapshot_min_to_keep,
            snapshot_max_age_hours=config.nvidia.snapshot_max_age_hours,
        )

    def _silver(self, t: str) -> str:
        """The full name of a Silver object. A Silver view that shows values under the wrong
        names is refused: Gold would store them that way."""
        return self._views.rightly_named(f"{self.cat}.{self.silver_ns}.{t}")

    def _gold(self, t: str) -> str:
        return f"{self.cat}.{self.gold_ns}.{t}"

    def _read_silver(self, t: str) -> DataFrame:
        return self.spark.table(self._silver(t))

    def _silver_objects(self) -> List[str]:
        """Names of the tables AND views in the Silver namespace.

        With NVIDIA_SILVER_MODE=view (the default) the Silver sensor objects are
        Iceberg views, and SHOW TABLES on an Iceberg catalog lists tables only, so
        the two listings are combined. A listing that cannot exist (no such namespace,
        no view support) counts as empty and is reported. Any other failure is raised:
        Gold tables built from half a listing would lack sensors without saying so.
        """
        namespace = f"{self.cat}.{self.silver_ns}"
        names = set()
        for statement in ("SHOW TABLES", "SHOW VIEWS"):
            try:
                rows = self.spark.sql(f"{statement} IN {namespace}").collect()
            except Exception as exc:
                if not (is_absent(exc, namespace) or "does not support views" in str(exc)):
                    raise
                print(f"  [WARN] {statement} IN {namespace}: {type(exc).__name__}: "
                      f"{str(exc).splitlines()[0][:160]}")
                continue
            # (namespace, name, isTemporary): a session's temporary views are not Silver
            names.update(r[1] for r in rows if not (len(r) > 2 and r[2]))
        return sorted(names)

    def _write_gold(self, df: DataFrame, table: str,
                    partition_by: Optional[List[str]] = None) -> int:
        full = self._gold(table)
        sort_by = self.GOLD_SORT_CONFIG.get(table)
        if sort_by:
            df = df.sortWithinPartitions(*sort_by)

        writer = (
            df.writeTo(full).using("iceberg")
            .tableProperty("format-version", "2")
            .tableProperty("write.target-file-size-bytes",
                           str(self.config.nvidia.target_file_size_bytes))
        )
        if partition_by:
            writer = writer.partitionedBy(*partition_by)
        writer.createOrReplace()

        metrics = self.GOLD_METRICS_CONFIG.get(table, [])
        apply_ad_table_optimizations(
            self.spark, full,
            sort_columns=sort_by,
            partition_columns=partition_by,
            metrics_columns=metrics or None,
            config=self._opt_cfg,
        )
        return self.spark.table(full).count()

    def _create_gold_view(self, table: str, sql: str) -> int:
        """Create a Gold view (zero storage mode)."""
        full = self._gold(table)
        self.spark.sql(f"CREATE OR REPLACE VIEW {full} AS {sql}")
        return self.spark.table(full).count()

    def _skip(self, sensor: str, wanted: str = "") -> int:
        """Leave a Gold table out because the dataset has no data of this sensor. Raises
        RuntimeError when Bronze has some, and only the view in Silver is missing."""
        namespace = f"{self.cat}.{self.bronze_ns}"
        held = sorted(r[1] for r in self.spark.sql(f"SHOW TABLES IN {namespace}").collect()
                      if r[1].startswith(sensor))
        if held:
            advice = ("build Silver first (python -m nvidia_ingestion.nvidia_runner silver)"
                      if not wanted or wanted in held else
                      "take the mode that fits (--lidar-mode or NVIDIA_LIDAR_MODE): blob reads lidar, "
                      "and decoded reads lidar_decoded, which only nvidia_runner bronze and all can fill")
            raise RuntimeError(f"Silver has no {wanted or sensor}, but {namespace} has "
                               f"{', '.join(held)}: {advice}")
        print(f"  [SKIP] neither Silver nor Bronze has {sensor} data")
        if self.tracker:
            self.tracker.end(rows_out=0)
        return 0

    # -- gold table builders -------------------------------------------------

    def build_lidar_with_ego(self) -> int:
        """Join lidar with ego-motion by clip_id."""
        print(f"[GOLD] lidar_with_ego ({'view' if self.view_mode else 'materialized'})")
        if self.tracker:
            self.tracker.begin("gold", "lidar_with_ego")

        lidar_tbl = ("lidar_decoded"
                      if self.config.nvidia.lidar_mode == "decoded"
                      else "lidar")
        if lidar_tbl not in self._silver_objects():
            return self._skip("lidar", lidar_tbl)

        if self.view_mode:
            columns = named_columns(self.spark, self._silver(lidar_tbl), "l")
            sql = (
                f"SELECT {columns}, e.ego_sample_count, e.ego_trajectory "
                f"FROM {self._silver(lidar_tbl)} l "
                f"LEFT JOIN ("
                f"  SELECT clip_id, "
                f"    count(*) AS ego_sample_count, "
                f"    collect_list(struct(timestamp, x, y, z, qw, qx, qy, qz)) AS ego_trajectory "
                f"  FROM {self._silver('egomotion')} "
                f"  GROUP BY clip_id"
                f") e ON l.clip_id = e.clip_id"
            )
            rows_out = self._create_gold_view("lidar_with_ego", sql)
        else:
            lidar = self._read_silver(lidar_tbl)
            egomotion = self._read_silver("egomotion")
            ego_agg = egomotion.groupBy("clip_id").agg(
                count("*").alias("ego_sample_count"),
                collect_list(
                    struct("timestamp", "x", "y", "z", "qw", "qx", "qy", "qz")
                ).alias("ego_trajectory"),
            )
            df = lidar.join(ego_agg, on="clip_id", how="left")
            rows_out = self._write_gold(df, "lidar_with_ego", partition_by=["clip_id"])

        if self.tracker:
            self.tracker.end(rows_out=rows_out)
        print(f"  [DONE] {self._gold('lidar_with_ego')}: {rows_out} rows")
        return rows_out

    def build_sensor_fusion_clip(self) -> int:
        """Join the collection context and sensor metadata for each source UUID."""
        print("[GOLD] sensor_fusion_clip (always materialized)")
        if self.tracker:
            self.tracker.begin("gold", "sensor_fusion_clip")

        df = self._read_silver("clip_index")
        for table in ("data_collection", "sensor_presence", "vehicle_dimensions"):
            other = self._read_silver(table)
            # The index owns shared attributes such as split and chunk.
            columns = [quoted(name) for name in other.columns if name not in df.columns]
            df = df.join(other.select("clip_id", *columns), on="clip_id", how="left")

        rows_out = self._write_gold(df, "sensor_fusion_clip", partition_by=["split"])
        if self.tracker:
            self.tracker.end(rows_out=rows_out)
        print(f"  [DONE] {self._gold('sensor_fusion_clip')}: {rows_out} rows")
        return rows_out

    def build_radar_ego_fusion(self) -> int:
        """Combine all radar sensor tables with ego-motion by clip_id."""
        print(f"[GOLD] radar_ego_fusion ({'view' if self.view_mode else 'materialized'})")
        if self.tracker:
            self.tracker.begin("gold", "radar_ego_fusion")

        # Discover radar tables and views in silver
        radar_tables = [t for t in self._silver_objects() if t.startswith("radar_")]
        if not radar_tables:
            return self._skip("radar")

        if self.view_mode:
            union_sql = radar_union_sql(self.spark, {
                self._silver(rt): rt.replace("radar_", "", 1) for rt in radar_tables})
            sql = (
                f"SELECT r.*, e.ego_sample_count "
                f"FROM ({union_sql}) r "
                f"LEFT JOIN ("
                f"  SELECT clip_id, count(*) AS ego_sample_count "
                f"  FROM {self._silver('egomotion')} "
                f"  GROUP BY clip_id"
                f") e ON r.clip_id = e.clip_id"
            )
            rows_out = self._create_gold_view("radar_ego_fusion", sql)
        else:
            # Materialized path (original logic)
            frames = []
            for rt in radar_tables:
                rdf = self._read_silver(rt)
                if "sensor_name" not in rdf.columns:
                    sensor_name = rt.replace("radar_", "", 1)
                    rdf = rdf.withColumn("sensor_name", lit(sensor_name))
                frames.append(rdf)

            combined = frames[0]
            for f in frames[1:]:
                combined = combined.unionByName(f, allowMissingColumns=True)

            if "clip_id" in combined.columns:
                egomotion = self._read_silver("egomotion")
                ego_agg = egomotion.groupBy("clip_id").agg(
                    count("*").alias("ego_sample_count"),
                )
                combined = combined.join(ego_agg, on="clip_id", how="left")

            rows_out = self._write_gold(combined, "radar_ego_fusion",
                                         partition_by=["sensor_name"])

        if self.tracker:
            self.tracker.end(rows_out=rows_out)
        print(f"  [DONE] {self._gold('radar_ego_fusion')}: {rows_out} rows")
        return rows_out

    # -- orchestrator --------------------------------------------------------

    def build_all(self) -> Dict[str, int]:
        results: Dict[str, int] = {}
        for name, fn in [
            ("lidar_with_ego", self.build_lidar_with_ego),
            ("sensor_fusion_clip", self.build_sensor_fusion_clip),
            ("radar_ego_fusion", self.build_radar_ego_fusion),
        ]:
            try:
                results[name] = fn()
            except Exception as e:
                print(f"  [ERROR] {name}: {e}")
                results[name] = -1
        return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run_gold_build(
    config: Optional[NvidiaPipelineConfig] = None,
    tracker: Optional[BenchmarkTracker] = None,
) -> Dict[str, int]:
    if config is None:
        config = NvidiaPipelineConfig()
    spark = build_spark_session(config, app_name="nvidia-gold")
    try:
        create_namespaces(spark, config)
        builder = NvidiaGoldBuilder(spark, config, tracker=tracker)
        return builder.build_all()
    finally:
        spark.stop()


if __name__ == "__main__":
    tracker = BenchmarkTracker("nvidia-gold")
    results = run_gold_build(tracker=tracker)
    tracker.print_summary()
    tracker.flush()

    print("\n" + "=" * 60)
    print("NVIDIA GOLD BUILD SUMMARY")
    print("=" * 60)
    for table, count in results.items():
        status = "+" if count >= 0 else "-"
        print(f"  {status} {table}: {count} rows")
    if min(results.values()) < 0:
        sys.exit(1)
