"""Land closed-loop rollouts in Iceberg as eval.rollout, keyed by nvidia_gold.episode.

Input: /user_data/rollouts.parquet, written on the host by evaluation/rollouts.py (one row per
AlpaSim or HUGSIM rollout found on disk, each with the episode_id it ran). This job joins every
row to its episode for the scenario class and the recording condition, reports rows whose
episode is missing from nvidia_gold.episode (rebuild the episode table first: episodes.py ->
build_episode_tables.py), and puts the runs of the file in the place of those that eval.rollout
has under the same name. The table is derived, so re-running after new rollouts land is the
update path.

Rows of other runs stay: those of land_runs.py, and those of a run that is no longer on disk. To
get rid of the latter, delete them by `run`.

    spark-submit nvidia_ingestion/build_rollout_table.py [--input /user_data/rollouts.parquet]
"""
import argparse

from pyspark.sql import functions as F
from pyspark.sql.types import NumericType

from nvidia_ingestion.config import NvidiaPipelineConfig, build_spark_session
from nvidia_ingestion.table_updates import land

# The columns that are no measurement; every other number is stored as double. The file has no type
# for a column that is empty in all rows, and Spark takes it for an int.
KINDS = {**dict.fromkeys(("rollout_key", "simulator", "run", "clip_id", "episode_id", "serving_mode", "twin",
                          "policy", "rollout", "scene_uuid", "simulator_version", "renderer_version",
                          "route_generator", "image_format", "camera", "bridge", "map_layers", "scenario_variant",
                          "outcome", "collected_at"), "string"),
         "seed": "bigint", "failed": "boolean"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="/user_data/rollouts.parquet")
    ap.add_argument("--namespace", default="eval")
    a = ap.parse_args()

    cfg = NvidiaPipelineConfig()
    spark = build_spark_session(cfg, app_name="build-rollout-table")
    cat = cfg.spark_catalog_name
    ep = spark.table(f"{cat}.{cfg.nvidia.namespace_gold}.episode").select("episode_id", "scenario_id", "condition", "kind")
    ro = spark.read.parquet(a.input)
    ro = ro.select(*(F.col(f.name).cast(KINDS.get(f.name) or (
        "double" if isinstance(f.dataType, NumericType) else f.dataType)).alias(f.name) for f in ro.schema))
    df = ro.join(ep, "episode_id", "left")
    missing = df.filter(F.col("scenario_id").isNull())
    n_missing = missing.count()
    print(f"[rollouts] {ro.count()} rollouts; {n_missing} without a matching episode")
    if n_missing:
        missing.select("simulator", "run", "episode_id").show(20, truncate=False)

    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {cat}.{a.namespace}")
    land(spark, f"{cat}.{a.namespace}.rollout", df, ("simulator", "run"))
    print(f"[rollouts] landed {ro.select('simulator', 'run').distinct().count()} runs in {cat}.{a.namespace}.rollout")
    (spark.table(f"{cat}.{a.namespace}.rollout")
        .groupBy("simulator", "serving_mode", "policy", "condition")
        .agg(F.count("*").alias("rollouts"), F.countDistinct("clip_id").alias("clips"),
             F.round(F.avg(F.col("failed").cast("double")), 3).alias("failed"))
        .orderBy("simulator", "serving_mode", "policy", "condition").show(60, truncate=False))


if __name__ == "__main__":
    main()
