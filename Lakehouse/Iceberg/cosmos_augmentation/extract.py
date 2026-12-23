"""
Clip extraction from Gold for Cosmos augmentation.

Reads the clips Gold selected (the `Clip` view that `pipeline.py --gold` builds) and
their metadata from the Bronze index tables. This module is read-only — it never
writes to nvidia_* tables.
"""

from dataclasses import dataclass
from typing import List

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

from .config import CosmosPipelineConfig

# Metadata columns copied onto each record when the table that holds them has them.
INDEX_COLUMNS = ("split", "clip_is_valid")                       # raw Bronze clip_index
COLLECTION_COLUMNS = ("country", "month", "hour_of_day", "platform_class")  # Bronze aux_data_collection


@dataclass
class ClipRecord:
    """Metadata for a single clip eligible for Cosmos generation."""

    clip_id: str
    split: str                       # train / val / test
    country: str = ""
    month: int = 0
    hour_of_day: int = 0
    platform_class: str = ""
    source_table: str = ""


def _metadata(spark: SparkSession, tables, wanted):
    """`clip_id` plus those of `wanted` columns that the first existing table of
    `tables` has, one row per clip; None if no table exists or none has a column."""
    for table in tables:
        if not spark.catalog.tableExists(table):
            continue
        source = spark.table(table)
        columns = [c for c in wanted if c in source.columns]
        if not columns:
            return None
        return source.select("clip_id", *columns).dropDuplicates(["clip_id"])
    return None


def extract_clips(
    spark: SparkSession,
    config: CosmosPipelineConfig,
) -> List[ClipRecord]:
    """The clips Gold selected, with the metadata generation uses.

    The clip ids are those of the Gold `Clip` view: Silver clips whose difficulty is
    above the Gold threshold. (The legacy `sensor_fusion_clip` table is not read: the
    current pipeline never builds it, and it held every valid clip rather than the
    Gold selection.) Split and validity come from the raw Bronze `clip_index`
    (`<bronze>_raw` as pipeline.py registers it, else `<bronze>`), country, month, hour
    and platform from Bronze `aux_data_collection`, each joined on the clip UUID and
    only where that table and column exist. A clip the index marks invalid is left out.

    Source UUIDs identify both the selected rows and their generation lineage.

    If max_clips is set in the config, only that many clips are returned, in clip_id
    order, so that the same call selects the same clips every time.
    """
    cat = config.spark_catalog_name
    table = f"{cat}.{config.nvidia.namespace_gold}.Clip"
    bronze = f"{cat}.{config.nvidia.namespace_bronze}"

    print(f"  Reading the Gold selection from {table} ...")
    df = spark.table(table).select("clip_id").distinct()

    index = _metadata(spark, [f"{bronze}_raw.clip_index", f"{bronze}.clip_index"], INDEX_COLUMNS)
    if index is not None:
        df = df.join(index, "clip_id", "left")
        if "clip_is_valid" in index.columns:
            df = df.filter(F.coalesce(F.col("clip_is_valid"), F.lit(True)))
    collection = _metadata(spark, [f"{bronze}.aux_data_collection"], COLLECTION_COLUMNS)
    if collection is not None:
        df = df.join(collection, "clip_id", "left")

    df = df.orderBy("clip_id")
    limit = config.cosmos.max_clips
    if limit > 0:
        df = df.limit(limit)

    records: List[ClipRecord] = []
    for row in df.collect():
        values = row.asDict()
        records.append(
            ClipRecord(
                clip_id=values["clip_id"],
                split=values.get("split") or "unknown",
                country=values.get("country") or "",
                month=values.get("month") or 0,
                hour_of_day=values.get("hour_of_day") or 0,
                platform_class=values.get("platform_class") or "",
                source_table=table,
            )
        )

    print(f"  Found {len(records)} eligible clips (limit={limit or 'ALL'})")
    return records
