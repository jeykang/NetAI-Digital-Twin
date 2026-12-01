"""Atomic updates for a subset of an Iceberg table."""
from uuid import uuid4

from pyspark.sql import functions as F


def ensure_table(spark, table, schema):
    columns = ", ".join(
        f"`{field.name}` {field.dataType.simpleString()}" + ("" if field.nullable else " NOT NULL")
        for field in schema
    )
    spark.sql(f"CREATE TABLE IF NOT EXISTS {table} ({columns}) "
              "USING iceberg TBLPROPERTIES ('format-version'='2')")


def replace_groups(spark, table, incoming, key, groups):
    """Replace all rows of the listed keys in a single snapshot, including empty groups."""
    ensure_table(spark, table, incoming.schema)
    additions = incoming.select(key, F.lit(False).alias("clearing"),
                                F.struct("*").alias("finding"))
    removals = groups.select(key).distinct().select(
        key, F.lit(True).alias("clearing"), F.lit(None).cast(incoming.schema).alias("finding"))
    view = "table_changes_" + uuid4().hex
    additions.unionByName(removals).createOrReplaceTempView(view)
    try:
        columns = ", ".join(f"`{c}`" for c in incoming.columns)
        values = ", ".join(f"s.finding.`{c}`" for c in incoming.columns)
        spark.sql(f"""
            MERGE INTO {table} t USING {view} s ON s.clearing AND t.`{key}` = s.`{key}`
            WHEN MATCHED THEN DELETE
            WHEN NOT MATCHED AND NOT s.clearing THEN INSERT ({columns}) VALUES ({values})
        """)
    finally:
        spark.catalog.dropTempView(view)
