"""
Configuration for Nvidia PhysicalAI Autonomous Vehicles dataset ingestion.

Extends the lakehouse config pattern with dataset-specific paths and settings
for ingesting from NFS-mounted HuggingFace Hub zip archives.
"""

from __future__ import annotations  # lazy annotations -> config importable without pyspark (CI)

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from pyspark.sql import SparkSession

from kaist_ingestion.config import (
    CatalogConfig,
    PipelineConfig,
    StorageConfig,
    _env,
)


_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_NFS_LOCAL = os.path.join(_PROJECT_ROOT, "netai-e2e", "nvidia-physicalai-av-subset")
SNAP_DEFAULT = _NFS_LOCAL if os.path.isdir(_NFS_LOCAL) else (
    "/mnt/netai-e2e/nvidia-physicalai-av-subset"
)

# Where ratarmount exposes the zip archives (fuse mode). One value for the tool that
# mounts them (fuse_mount) and for everything that reads them (register_bronze,
# pipeline, nvidia_runner): with two different defaults, registration looked where
# nothing was mounted, registered no sensor data and still reported success.
DEFAULT_FUSE_ROOT = _env("NVIDIA_FUSE_ROOT", "/mnt/nvidia-fuse")

# Original full dataset (kept as reference for pipelines that need it)
SNAP_FULL = (
    "/mnt/datax/hub/datasets--nvidia--PhysicalAI-Autonomous-Vehicles"
    "/snapshots/0c8e5b7813562ab6e907e55db6ead3351922073f"
)


@dataclass
class NvidiaConfig:
    """Nvidia PhysicalAI dataset-specific configuration."""

    source_path: str = field(
        default_factory=lambda: _env("NVIDIA_SOURCE_PATH", SNAP_DEFAULT)
    )

    # Iceberg namespace names (env-overridable for multi-env / multi-tenant deploys)
    namespace_bronze: str = field(default_factory=lambda: _env("NVIDIA_NS_BRONZE", "nvidia_bronze"))
    namespace_silver: str = field(default_factory=lambda: _env("NVIDIA_NS_SILVER", "nvidia_silver"))
    namespace_gold: str = field(default_factory=lambda: _env("NVIDIA_NS_GOLD", "nvidia_gold"))

    # Performance tuning
    target_file_size_bytes: int = 134_217_728  # 128 MB
    shuffle_partitions: int = 200

    # Ingestion limits (set to 0 for unlimited)
    max_zip_chunks: int = 0  # 0 = all chunks
    max_clips_per_chunk: int = 0  # 0 = all clips inside each chunk

    # Lidar decode mode: "blob" keeps Draco binary, "decoded" expands to x/y/z
    lidar_mode: str = field(
        default_factory=lambda: _env("NVIDIA_LIDAR_MODE", "blob")
    )

    # Spark driver memory (larger than default for big parquet concat)
    driver_memory: str = field(
        default_factory=lambda: _env("SPARK_DRIVER_MEMORY", "32g")
    )

    # Silver layer mode: "inplace" rewrites parquet files on disk with
    # enrichment columns (clip_id, sensor_name); "view" creates SQL views.
    silver_mode: str = field(
        default_factory=lambda: _env("NVIDIA_SILVER_MODE", "view")
    )

    # Gold layer mode: "materialized" (default) or "view" (zero storage)
    gold_mode: str = field(
        default_factory=lambda: _env("NVIDIA_GOLD_MODE", "materialized")
    )

    # Gold is selected from Silver. Set NVIDIA_GOLD_ALLOW_BRONZE=1 to let Gold
    # scoring read Bronze when no Silver layer exists (unfiltered clips; for
    # experiments only). A Silver layer that exists but cannot be read is an error.
    gold_allow_bronze: bool = field(
        default_factory=lambda: _env("NVIDIA_GOLD_ALLOW_BRONZE", "0").strip().lower()
        in ("1", "true", "yes")
    )

    # AD-Specific Iceberg optimisation defaults
    snapshot_min_to_keep: int = 10
    snapshot_max_age_hours: int = 168
    write_distribution_mode: str = "hash"
    overwrite_existing: bool = True


@dataclass
class NvidiaPipelineConfig:
    """Complete pipeline configuration for the Nvidia dataset."""

    storage: StorageConfig = field(default_factory=StorageConfig)
    catalog: CatalogConfig = field(default_factory=CatalogConfig)
    nvidia: NvidiaConfig = field(default_factory=NvidiaConfig)
    spark_catalog_name: str = field(default_factory=lambda: _env("SPARK_CATALOG_NAME", "iceberg"))
    # The name the same catalog has in Trino: the file name of its properties file
    # (trino/etc/catalog/iceberg.properties -> "iceberg"). The Silver and Gold views
    # carry their query a second time, written for Trino, and that text names the
    # catalog (trino_views.py). Not set: the Spark name. "off": no text for Trino.
    trino_catalog_name: Optional[str] = field(
        default_factory=lambda: os.environ.get("TRINO_CATALOG_NAME") or None
    )

    @property
    def trino_catalog(self) -> str:
        """Catalog name for the Trino text of a view; empty when none is to be written."""
        name = (self.trino_catalog_name or "").strip()
        if name.lower() == "off":
            return ""
        return name or self.spark_catalog_name


def build_spark_session(config: NvidiaPipelineConfig, app_name: str = "nvidia-ingestion"):
    """Build a SparkSession with Iceberg, S3/Polaris, and memory tuning."""
    from pyspark.sql import SparkSession  # lazy: only needed to actually build a session

    catalog = config.spark_catalog_name
    storage = config.storage
    cat_cfg = config.catalog
    nv = config.nvidia

    # PYSPARK_SUBMIT_ARGS must be set BEFORE SparkSession creation so the
    # JVM launcher picks up --driver-memory (SparkConf is too late for local mode).
    os.environ["PYSPARK_SUBMIT_ARGS"] = (
        f"--driver-memory {nv.driver_memory} pyspark-shell"
    )

    builder = (
        SparkSession.builder.appName(app_name)
        .config("spark.driver.memory", nv.driver_memory)
        .config("spark.sql.defaultCatalog", catalog)
        # Iceberg catalog
        .config(f"spark.sql.catalog.{catalog}", "org.apache.iceberg.spark.SparkCatalog")
        .config(f"spark.sql.catalog.{catalog}.catalog-impl", "org.apache.iceberg.rest.RESTCatalog")
        .config(f"spark.sql.catalog.{catalog}.uri", cat_cfg.uri)
        .config(f"spark.sql.catalog.{catalog}.warehouse", cat_cfg.warehouse)
        # ResolvingFileIO: handles both file:// (NFS/FUSE) and s3:// (MinIO) paths
        .config(f"spark.sql.catalog.{catalog}.io-impl", "org.apache.iceberg.io.ResolvingFileIO")
        .config(f"spark.sql.catalog.{catalog}.s3.endpoint", storage.endpoint)
        .config(f"spark.sql.catalog.{catalog}.s3.path-style-access", str(storage.path_style_access).lower())
        .config(f"spark.sql.catalog.{catalog}.s3.access-key-id", storage.access_key)
        .config(f"spark.sql.catalog.{catalog}.s3.secret-access-key", storage.secret_key)
        # OAuth2
        .config(f"spark.sql.catalog.{catalog}.oauth2-server-uri", cat_cfg.oauth2_server_uri)
        .config(f"spark.sql.catalog.{catalog}.credential", cat_cfg.credential)
        .config(f"spark.sql.catalog.{catalog}.scope", cat_cfg.scope)
        .config(f"spark.sql.catalog.{catalog}.oauth2.server-uri", cat_cfg.oauth2_server_uri)
        .config(f"spark.sql.catalog.{catalog}.oauth2.credential", cat_cfg.credential)
        .config(f"spark.sql.catalog.{catalog}.oauth2.scope", cat_cfg.scope)
        # Hadoop S3A
        .config("spark.hadoop.fs.s3a.endpoint", storage.endpoint)
        .config("spark.hadoop.fs.s3a.access.key", storage.access_key)
        .config("spark.hadoop.fs.s3a.secret.key", storage.secret_key)
        .config("spark.hadoop.fs.s3a.path.style.access", str(storage.path_style_access).lower())
        .config("spark.hadoop.fs.s3a.connection.ssl.enabled", "false")
        .config("spark.hadoop.fs.s3a.impl", "org.apache.hadoop.fs.s3a.S3AFileSystem")
        .config("spark.hadoop.fs.s3a.aws.credentials.provider",
                "org.apache.hadoop.fs.s3a.SimpleAWSCredentialsProvider")
        .config("spark.hadoop.fs.s3a.region", storage.region)
        # Map s3:// scheme to S3A (Polaris catalog returns s3:// paths)
        .config("spark.hadoop.fs.s3.impl", "org.apache.hadoop.fs.s3a.S3AFileSystem")
        # Tuning
        .config("spark.sql.shuffle.partitions", str(nv.shuffle_partitions))
        .config("spark.sql.iceberg.write.target-file-size-bytes", str(nv.target_file_size_bytes))
        # Use zstd compression for ~30-40% smaller Parquet files vs default snappy
        .config("spark.sql.parquet.compression.codec", "zstd")
        # Memory overhead for off-heap Arrow/Parquet buffers (10 TB dataset)
        .config("spark.driver.memoryOverhead", "4g")
        # Local mode parallelism: use all available cores
        .config("spark.master", "local[*]")
        # Adaptive query execution for better join/shuffle performance
        .config("spark.sql.adaptive.enabled", "true")
        .config("spark.sql.adaptive.coalescePartitions.enabled", "true")
        # Extensions
        .config("spark.sql.extensions",
                "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions")
    )
    return builder.getOrCreate()


def create_namespaces(spark, config: NvidiaPipelineConfig):
    """Create bronze/silver/gold namespaces for the Nvidia dataset."""
    catalog = config.spark_catalog_name
    for ns in [
        config.nvidia.namespace_bronze,
        config.nvidia.namespace_silver,
        config.nvidia.namespace_gold,
    ]:
        spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {catalog}.{ns}")
        print(f"  Ensured namespace: {catalog}.{ns}")
