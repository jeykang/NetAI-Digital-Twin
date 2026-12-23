"""
Ingest Cosmos-generated videos into the lakehouse.

Uploads MP4s to MinIO and writes metadata + lineage into a dedicated
nvidia_cosmos Iceberg namespace.  Never touches nvidia_bronze/silver/gold.
"""

import io
import hashlib
import json
import time
from datetime import datetime, timezone
from typing import List
from uuid import uuid4

import boto3
from pyspark.sql import SparkSession
from pyspark.sql.types import (
    DoubleType,
    IntegerType,
    StringType,
    StructField,
    StructType,
    TimestampType,
)

from kaist_ingestion.config import KAISTConfig, apply_ad_table_optimizations

from .config import CosmosPipelineConfig, create_namespace
from .generate import GeneratedVideo


# ── Iceberg schemas ──────────────────────────────────────────────────────────

GENERATED_SCENES_SCHEMA = StructType([
    StructField("clip_id", StringType(), False),
    StructField("variation", StringType(), False),
    StructField("prompt", StringType(), False),
    StructField("model", StringType(), False),
    StructField("seed", IntegerType(), True),
    StructField("video_s3_uri", StringType(), False),
    StructField("generation_time_s", DoubleType(), False),
    StructField("source_split", StringType(), True),
    StructField("created_at", TimestampType(), False),
])

GENERATION_LINEAGE_SCHEMA = StructType([
    StructField("source_clip_id", StringType(), False),
    StructField("source_table", StringType(), False),
    StructField("variation", StringType(), False),
    StructField("generated_video_uri", StringType(), False),
    StructField("model", StringType(), False),
    StructField("created_at", TimestampType(), False),
])


class CosmosResultIngester:
    """Uploads generated videos to MinIO and records metadata in Iceberg."""

    SCENES_TABLE = "generated_scenes"
    LINEAGE_TABLE = "generation_lineage"

    def __init__(self, spark: SparkSession, config: CosmosPipelineConfig):
        self.spark = spark
        self.config = config
        self.cat = config.spark_catalog_name
        self.ns = config.cosmos.namespace
        self.s3_prefix = config.cosmos.output_s3_prefix
        self.bucket = config.storage.bucket

        create_namespace(spark, config)

        self._s3 = boto3.client(
            "s3",
            endpoint_url=config.storage.endpoint,
            aws_access_key_id=config.storage.access_key,
            aws_secret_access_key=config.storage.secret_key,
            region_name=config.storage.region,
        )

    def _fqn(self, table: str) -> str:
        return f"{self.cat}.{self.ns}.{table}"

    # ── S3 upload ────────────────────────────────────────────────────────

    def _video_key(self, video: GeneratedVideo) -> str:
        # A second seed, model or output must not overwrite an earlier artifact.
        identity = json.dumps([video.model, video.seed, video.prompt]).encode()
        digest = hashlib.sha256(identity + b"\x00")
        digest.update(video.video_bytes)
        return f"{self.s3_prefix}/{video.clip_id}/{video.variation}/{digest.hexdigest()}.mp4"

    def _catalog_commit(self, table, commit):
        # Hadoop-backed catalogs can reject concurrent branch metadata updates
        # even when the branches differ. Replan only known optimistic conflicts.
        from py4j.protocol import Py4JJavaError
        for attempt in range(5):
            try:
                return commit()
            except Py4JJavaError as exc:
                cause = exc.java_exception
                while cause is not None:
                    if cause.getClass().getName() == "org.apache.iceberg.exceptions.CommitFailedException":
                        break
                    cause = cause.getCause()
                if cause is None or attempt == 4:
                    raise
                self.spark.catalog.refreshTable(table)
                time.sleep(0.05 * 2**attempt)

    def _append_new(self, df, table: str, uri_column: str, partition=None):
        """Keep a retry of a committed artifact from adding a second catalog row."""
        from pyspark.errors import AnalysisException
        df = df.dropDuplicates([uri_column])
        if not self.spark.catalog.tableExists(table):
            writer = df.writeTo(table).using("iceberg").tableProperty("format-version", "2")
            if partition:
                writer = writer.partitionedBy(partition)
            try:
                writer.create()
                return
            except AnalysisException:
                if not self.spark.catalog.tableExists(table):
                    raise
        # Compare with a fixed snapshot on a short-lived Iceberg branch. A main
        # branch that advanced concurrently cannot fast-forward to a sibling
        # snapshot; recompute the anti-join on the new base before publishing.
        identifier = table.split(".", 1)[1]
        for attempt in range(3):
            branch = "ingest_" + uuid4().hex
            self._catalog_commit(table, lambda: self.spark.sql(f"ALTER TABLE {table} CREATE BRANCH {branch}"))
            try:
                target = f"{table}.branch_{branch}"
                existing = self.spark.table(target).select(uri_column)
                new = df.join(existing, uri_column, "left_anti").select(*df.columns)
                if new.isEmpty():
                    return
                self._catalog_commit(table, lambda: new.writeTo(target).append())
                try:
                    self._catalog_commit(table, lambda: self.spark.sql(
                        f"CALL {self.cat}.system.fast_forward('{identifier}', 'main', '{branch}')"))
                    return
                except Exception:
                    # Retry only if main no longer points to the branch's parent.
                    refs = {r.name: r.snapshot_id for r in self.spark.table(table + ".refs").collect()}
                    parent = (self.spark.table(table + ".snapshots")
                              .where(f"snapshot_id = {int(refs[branch])}").select("parent_id").first())
                    if attempt == 2 or refs["main"] == parent.parent_id:
                        raise
            finally:
                self._catalog_commit(table, lambda: self.spark.sql(f"ALTER TABLE {table} DROP BRANCH IF EXISTS {branch}"))

    def upload_video(self, video: GeneratedVideo) -> str:
        """Upload an MP4 to MinIO and return its S3 URI."""
        key = self._video_key(video)
        self._s3.upload_fileobj(
            io.BytesIO(video.video_bytes),
            self.bucket,
            key,
            ExtraArgs={"ContentType": "video/mp4"},
        )
        uri = f"s3://{self.bucket}/{key}"
        return uri

    # ── Metadata table ───────────────────────────────────────────────────

    def write_metadata(self, videos: List[GeneratedVideo]) -> int:
        """Write generation metadata to the generated_scenes Iceberg table.

        Creates the table on first call; appends on subsequent calls.
        Returns the number of rows written.
        """
        if not videos:
            return 0

        now = datetime.now(timezone.utc)
        rows = []
        for v in videos:
            s3_uri = self.upload_video(v)
            rows.append((
                v.clip_id,
                v.variation,
                v.prompt,
                v.model,
                v.seed,
                s3_uri,
                v.generation_time_s,
                v.source_split,
                now,
            ))

        df = self.spark.createDataFrame(rows, schema=GENERATED_SCENES_SCHEMA)
        fqn = self._fqn(self.SCENES_TABLE)

        self._append_new(df, fqn, "video_s3_uri", partition="variation")

        # Apply AD-style optimizations (sort, metrics, snapshot retention)
        opt_cfg = KAISTConfig(
            write_distribution_mode=self.config.nvidia.write_distribution_mode,
            snapshot_min_to_keep=self.config.nvidia.snapshot_min_to_keep,
            snapshot_max_age_hours=self.config.nvidia.snapshot_max_age_hours,
        )
        apply_ad_table_optimizations(
            self.spark,
            fqn,
            sort_columns=["clip_id"],
            partition_columns=["variation"],
            metrics_columns=["clip_id", "variation", "source_split"],
            config=opt_cfg,
        )

        print(f"  Wrote {len(rows)} rows to {fqn}")
        return len(rows)

    # ── Lineage table ────────────────────────────────────────────────────

    def write_lineage(self, videos: List[GeneratedVideo]) -> int:
        """Write source→synthetic lineage records for traceability.

        Each row links a source clip to a generated video, enabling
        downstream consumers to trace augmented data back to its origin.
        """
        if not videos:
            return 0

        now = datetime.now(timezone.utc)
        gold_ns = self.config.nvidia.namespace_gold
        # the table the clip was selected from; the Gold selection unless the video says otherwise
        default_source = f"{self.cat}.{gold_ns}.Clip"

        rows = []
        for v in videos:
            s3_uri = f"s3://{self.bucket}/{self._video_key(v)}"
            rows.append((
                v.clip_id,
                getattr(v, "source_table", "") or default_source,
                v.variation,
                s3_uri,
                v.model,
                now,
            ))

        df = self.spark.createDataFrame(rows, schema=GENERATION_LINEAGE_SCHEMA)
        fqn = self._fqn(self.LINEAGE_TABLE)

        self._append_new(df, fqn, "generated_video_uri")

        print(f"  Wrote {len(rows)} lineage rows to {fqn}")
        return len(rows)
