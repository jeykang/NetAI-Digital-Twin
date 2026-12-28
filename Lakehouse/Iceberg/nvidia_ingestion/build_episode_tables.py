"""Land the scenario x episode space in Iceberg: nvidia_gold.episode and nvidia_gold.scenario.

Input: the parquet files evaluation/episodes.py writes under user_data/ (the
spark-iceberg container sees that directory at /user_data). Every file carries the
same explicit schema; this job unions them, keeps one row per episode_id (that of the
file written last), writes the episode table, and derives the scenario table from it
(one row per distinct scenario class: condition x augmentation x serving mode, with
counts) so there is a single source of truth. Files written before 2026-10-06 carry the
old column names `validator_mode` and `n_agents`; they are renamed to `serving_mode` and
`n_actors` on read (TERMINOLOGY.md), so old and new files union without regenerating
either.

The recording condition in the files is only as good as the rule and the sky measurements
of the day each file was written. So the job works it out again for every clip, from the
dataset's metadata and its .sky file, and builds scenario_id from the result: all rows of
a clip carry one condition, whichever file they come from. In a container that does not
have the dataset, every clip gets the condition the newest file gives it, and the job
says so. Rows of clips that are not part of the published dataset any more (withdrawn.py)
are left out: the files can be older than the removal of a clip.

evaluation/episodes.py and evaluation/fig_scenario_space.py use the same functions. They have pyarrow and no pyspark; the job has pyspark, and the Python that
spark-submit starts has no pyarrow, so each reads the two files its own way.

The episode table keeps the canonical Episode columns (episode_id, from_clip_id,
to_clip_id, frame_id_list) and adds the validator-facing ones; it lives in the Gold
namespace because episodes are curation products, not recorded data.

    spark-submit nvidia_ingestion/build_episode_tables.py [--inputs "/user_data/episodes_*.parquet"]
"""
import argparse
import glob
import os
import sys

from nvidia_ingestion.config import (NvidiaConfig, NvidiaPipelineConfig, build_spark_session,
                                     create_namespaces)
from nvidia_ingestion.daylight import condition_label
from nvidia_ingestion.withdrawn import withdrawn_clip_ids


def label_files(root=None):
    """The two files a clip's recording condition is worked out from: the dataset's metadata
    and the sky brightness that sky_brightness_runner.py measured on the footage."""
    root = root or NvidiaConfig().source_path
    return (os.path.join(root, "metadata", "data_collection.parquet"),
            os.path.join(root, ".sky", "sky_brightness.parquet"))


def read_columns(path, columns):
    """Rows of a parquet file, for the tools that have pyarrow. Raises OSError when the file
    cannot be opened."""
    import pyarrow.parquet as pq

    t = pq.read_table(path, columns=columns).to_pydict()    # not from an open file: see parquet_in_zip.py
    return list(zip(*(t[c] for c in columns)))


def measured_sky(sky, read=read_columns):
    """clip_id -> sky brightness, from the file of sky_brightness_runner.py. Empty if no footage has been measured yet."""
    try:
        return dict(read(sky, ["clip_id", "sky_value"]))
    except FileNotFoundError:
        return {}


def clip_conditions(clips, meta, sky, read=read_columns):
    """clip_id -> recording condition for each of `clips` (daylight.condition_label): from the
    measured sky where there is a value, else from the sun's position for the clip's country,
    month and hour. A clip that is not in the metadata is "unknown". Raises OSError when the
    metadata cannot be opened."""
    measured, out = measured_sky(sky, read), dict.fromkeys(clips, "unknown")
    out.update((c, condition_label(h, m, co, measured.get(c)))
               for c, h, m, co in read(meta, ["clip_id", "hour_of_day", "month", "country"])
               if c in out)
    return out


def one_condition_per_clip(labelled, root=None, read=read_columns):
    """clip_id -> the condition that all rows of the clip get, without the clips that are
    withdrawn from the dataset. `labelled` are the (clip_id, condition) pairs of the episode
    files, the newest ones first; `root` is the dataset (default: NVIDIA_SOURCE_PATH)."""
    root = root or NvidiaConfig().source_path
    meta, sky = label_files(root)
    labelled, blocked, newest = list(labelled), withdrawn_clip_ids(root), {}
    withdrawn = {clip for clip, _ in labelled if clip in blocked}
    if withdrawn:
        print(f"[episodes] {len(withdrawn)} clips are withdrawn from the dataset: their episodes are left out")
        labelled = [(clip, condition) for clip, condition in labelled if clip not in blocked]
    for clip, condition in labelled:
        newest.setdefault(clip, condition)
    try:
        out = clip_conditions(newest, meta, sky, read)
        print(f"[episodes] recording condition by the current rule, from {meta}"
              + (f" and {sky}" if os.path.exists(sky) else "; no sky brightness has been measured"))
    except OSError as e:
        out = newest
        print(f"[episodes] the dataset cannot be read here ({e}), so the recording condition is "
              "not worked out again: every clip gets the one the newest file gives it")
    changed = {clip for clip, condition in labelled if condition != out[clip]}
    print(f"[episodes] {len(out)} clips, {sum(c == 'unknown' for c in out.values())} of them "
          f"'unknown'; {len(changed)} had another condition in at least one file")
    return out


def main():
    from pyspark.sql import Window
    from pyspark.sql import functions as F

    ap = argparse.ArgumentParser()
    ap.add_argument("--inputs", default="/user_data/episodes_*.parquet")
    ap.add_argument("--dataset-root", default=None,
                    help="dataset whose metadata and .sky file give the recording condition "
                         "(default: NVIDIA_SOURCE_PATH, or else its usual mount)")
    ap.add_argument("--table-prefix", default="", help="e.g. 'test_' to write test_episode/test_scenario")
    a = ap.parse_args()

    files = sorted(glob.glob(a.inputs))
    if not files:
        sys.exit(f"no inputs match {a.inputs}")
    cfg = NvidiaPipelineConfig()
    spark = build_spark_session(cfg, app_name="build-episode-tables")
    create_namespaces(spark, cfg)
    ns = f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}"

    parts = []
    for f in files:
        d = spark.read.parquet(f)
        for old, new in (("validator_mode", "serving_mode"), ("n_agents", "n_actors")):
            if old in d.columns:
                d = d.withColumnRenamed(old, new)
        parts.append(d)
    ep = parts[0]
    for d in parts[1:]:
        ep = ep.unionByName(d, allowMissingColumns=True)
    columns = ep.columns

    def read(path, names):
        with open(path, "rb"):          # OSError for a file that is not there, as in read_columns
            pass
        return spark.read.parquet("file://" + os.path.abspath(path)).select(*names).collect()

    # created_at says when a row was written; the time on a file that was copied here does not.
    labelled = (ep.groupBy("clip_id", "condition").agg(F.max("created_at").alias("written"))
                  .orderBy(F.desc("written"), "condition").collect())
    condition = one_condition_per_clip([(r.clip_id, r.condition) for r in labelled], a.dataset_root, read)
    newest = Window.partitionBy("episode_id").orderBy(F.desc("created_at"))
    ep = (ep.withColumn("_row", F.row_number().over(newest)).filter("_row = 1").drop("condition")
            .join(F.broadcast(spark.createDataFrame(list(condition.items()),
                                                    "clip_id string, condition string")), "clip_id")
            .withColumn("scenario_id", F.concat_ws("|", "condition", "augmentation", "serving_mode"))
            .select(*columns))
    print(f"[episodes] {ep.count()} episodes from {len(files)} file(s)")
    ep.writeTo(f"{ns}.{a.table_prefix}episode").using("iceberg") \
        .tableProperty("format-version", "2").createOrReplace()

    scen = (ep.groupBy("scenario_id", "condition", "augmentation", "serving_mode")
              .agg(F.count("*").alias("n_episodes"),
                   F.countDistinct("clip_id").alias("n_clips"),
                   F.sum(F.when(F.col("kind") == "decision_window", 1).otherwise(0)).alias("n_decision_windows"),
                   F.sum(F.when(F.col("kind") == "aug_window", 1).otherwise(0)).alias("n_aug_windows"),
                   F.sum(F.when(F.col("kind") == "nurec_scene", 1).otherwise(0)).alias("n_nurec_scenes"),
                   F.sum(F.when(F.col("kind") == "twin_scene", 1).otherwise(0)).alias("n_twin_scenes"),
                   F.avg("n_actors").alias("mean_actors_at_t0"))
              .withColumn("description",
                          F.concat(F.lit("recorded "), F.col("condition"), F.lit(" clips, "),
                                   F.when(F.col("augmentation") == "none", F.lit("no augmentation"))
                                    .otherwise(F.concat(F.lit("augmented by "), F.col("augmentation"))),
                                   F.lit(", served as "), F.col("serving_mode")))
              .orderBy(F.desc("n_episodes")))
    scen.writeTo(f"{ns}.{a.table_prefix}scenario").using("iceberg") \
        .tableProperty("format-version", "2").createOrReplace()
    print(f"[scenarios] {scen.count()} scenarios")
    scen.show(40, truncate=False)
    spark.stop()


if __name__ == "__main__":
    main()
