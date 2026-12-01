"""Register immutable external Parquets by their original URI in one table publication."""

from functools import partial
from pathlib import Path


def _uri(path: str) -> str:
    # Hadoop Path(String) performs its own encoding. Pre-escaping a space here
    # would make Spark look for a literal percent-encoded filename.
    return path if "://" in path else f"file://{Path(path).absolute()}"


def add_parquet_files(spark, table, source: str | list[str]) -> None:
    """Import directory or individual file footers using Iceberg's bulk add_files API."""
    util = spark._jvm.org.apache.iceberg.spark.SparkTableUtil
    java = spark._jvm.java.util
    partitions = java.ArrayList()
    values = java.Collections.emptyMap()
    for path in [source] if isinstance(source, str) else source:
        partitions.add(util.SparkPartition(values, _uri(path), "parquet"))
    metadata = table.properties().getOrDefault(
        "write.metadata.path", table.location().rstrip("/") + "/metadata"
    )
    util.importSparkPartitions(
        spark._jsparkSession, partitions, table, table.spec(), metadata, True, 1
    )


def register_batches(spark, full_table, first, remaining=(), append=None) -> int:
    """Stage all imports using the same catalog transaction as Spark's atomic RTAS."""
    schema_uri = _uri(first if isinstance(first, str) else first[0])
    schema = spark.read.parquet(schema_uri)._jdf.schema()
    jvm = spark._jvm
    iceberg = jvm.org.apache.iceberg
    identifier = iceberg.spark.Spark3Util.catalogAndIdentifier(spark._jsparkSession, full_table)
    transforms = spark.sparkContext._gateway.new_array(
        jvm.org.apache.spark.sql.connector.expressions.Transform, 0
    )
    properties = jvm.java.util.HashMap()
    properties.put("format-version", "2")
    properties.put("gc.enabled", "false")
    staged = identifier.catalog().stageCreateOrReplace(
        identifier.identifier(), schema, transforms, properties
    )
    try:
        table = staged.table()
        mapping = iceberg.mapping.MappingUtil.create(table.schema())
        table.updateProperties().set(
            "schema.name-mapping.default", iceberg.mapping.NameMappingParser.toJson(mapping)
        ).commit()
        add_parquet_files(spark, table, first)
        append_batch = append or partial(add_parquet_files, spark)
        for batch in remaining:
            append_batch(table, batch)
        staged.commitStagedChanges()
    except Exception:
        # No catalog entry or new current snapshot has been published on an import
        # failure. Never purge external files or revert unrelated catalog commits.
        staged.abortStagedChanges()
        raise
    spark.catalog.refreshTable(full_table)
    return spark.table(full_table).count()


def register_parquet_files(spark, full_table: str, paths: list[str], batch_size: int) -> int:
    """Replace an external table with bounded imports in a single publication."""
    batches = (paths[i:i + batch_size] for i in range(0, len(paths), batch_size))
    return register_batches(spark, full_table, next(batches), batches)
