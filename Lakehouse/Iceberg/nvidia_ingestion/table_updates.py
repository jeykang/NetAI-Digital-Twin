"""Atomic updates of an Iceberg table: a subset of its rows, or a load of several writes."""
import json
from uuid import uuid4

from pyspark.sql import functions as F
from pyspark.sql.types import StructType

from .parquet_registration import widest

# Branch that carries a load until it is published. One name per table, so a branch left
# behind by a run that was killed is simply taken over by the next load.
LOAD_BRANCH = "ingest_load"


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


def stored_types(spark, df) -> dict:
    """{column: type} of a DataFrame once it is stored in Iceberg, which has no 8- or
    16-bit integers, for one."""
    util = spark._jvm.org.apache.iceberg.spark.SparkSchemaUtil
    schema = util.convert(util.convert(df._jdf.schema()))
    return {f.name: f.dataType for f in StructType.fromJson(json.loads(schema.json()))}


def holds(stored, incoming) -> bool:
    """Whether a column of the stored type takes every value of the incoming type."""
    wide = widest([stored, incoming])
    return wide is not None and wide.simpleString() == stored.simpleString()


def layout_changes(spark, current, incoming):
    """What has to change in a table with the columns of one DataFrame to store the other.

    Compared as Iceberg holds them, so a column is not reported as changed only because
    the table widened it. Column order and nullability are not part of the layout: writes
    match columns by name.
    """
    old, new = stored_types(spark, current), stored_types(spark, incoming)
    return ([f"{c} removed" for c in old if c not in new]
            + [f"{c} added" for c in new if c not in old]
            + [f"{c}: {old[c].simpleString()} -> {new[c].simpleString()}"
               for c in old if c in new and not holds(old[c], new[c])])


class StagedLoad:
    """Fill a table in several writes and publish them in one commit.

    The writes go to a branch of the table, which readers of the table do not see.
    `publish` then moves the table to the loaded rows with one fast-forward of its main
    branch (Iceberg's write-audit-publish flow), so a load that stops half-way leaves the
    table exactly as it was. Nothing is deleted from a table that existed before the load:
    like any replaced data, the rows it supersedes stay in the table history.

    A table that does not exist yet is created empty first and removed again if the load
    fails. A table whose columns differ from the incoming data cannot carry the load on a
    branch (an Iceberg table has one schema), so it is replaced by an empty table of the
    new layout before the load starts; it is then empty, never partial, until `publish`.

    A later batch can have more columns than the first one, or wider numbers. The table
    gets them at once, also for the rows that readers see meanwhile: a new column is NULL
    there, and a widened one keeps its values.
    """

    def __init__(self, spark, table, branch=LOAD_BRANCH):
        self.spark, self.table, self.branch = spark, table, branch
        self.catalog, self.identifier = table.split(".", 1)
        self.staged = f"{table}.branch_{branch}"
        self.started = False     # the branch exists and holds at least the first write
        self.created = False     # the table was made by this load and is not published yet
        self.superseded = None   # snapshot that held the previous layout, if it was replaced
        self.changes = []        # columns that a later batch added or widened

    def write(self, df):
        """Add one batch to the load. The first one replaces the table's rows - on the branch."""
        if self.started:
            self._fit(df).writeTo(self.staged).append()
            return
        self._prepare(df)
        self.spark.sql(f"ALTER TABLE {self.table} CREATE OR REPLACE BRANCH {self.branch}")
        self.started = True
        df.writeTo(self.staged).overwrite(F.lit(True))

    def _fit(self, df):
        """Give the table the columns that a later batch needs, and the batch those it lacks.

        Spark casts what it writes to the type of the stored column: 0.5 becomes 0 in an
        integer column, without an error. So int is widened to bigint and float to double.
        Iceberg cannot change other types; there the batch is refused if it has a value that
        the cast would change.
        """
        stored = stored_types(self.spark, self.spark.table(self.table))
        incoming = stored_types(self.spark, df)
        for name, kind in incoming.items():
            column, held = "`" + name.replace("`", "``") + "`", stored.get(name)
            if held is None:
                change = f"ADD COLUMN {column} {kind.simpleString()}"
            elif holds(held, kind):
                continue
            elif widest([held, kind]) is not None and kind.typeName() != "array":
                change = f"ALTER COLUMN {column} TYPE {kind.simpleString()}"
            else:
                value = F.col(column)
                clip = ["clip_id"] if "clip_id" in incoming else []
                altered = df.where(~value.eqNullSafe(value.cast(held).cast(kind))) \
                    .select(*clip, value).first()
                if altered:
                    raise ValueError(
                        f"{self.table}: column {name!r} holds {held.simpleString()}, but this batch "
                        f"has {kind.simpleString()} values that would change in it: {altered}")
                continue
            print(f"  [LAYOUT] {self.table}: {change}")
            self.spark.sql(f"ALTER TABLE {self.table} {change}")
            self.changes.append(change)
        for name, kind in stored.items():
            if name not in incoming:
                df = df.withColumn(name, F.lit(None).cast(kind))
        return df

    def _prepare(self, df):
        empty = df.limit(0).writeTo(self.table).using("iceberg").tableProperty("format-version", "2")
        if not self.spark.catalog.tableExists(self.table):
            empty.create()
            self.created = True
            return
        changes = layout_changes(self.spark, self.spark.table(self.table), df)
        if not changes:
            return
        current = self.spark.sql(
            f"SELECT snapshot_id FROM {self.table}.refs WHERE name = 'main'").first()
        self.superseded = current[0] if current else None
        print(f"  [LAYOUT] {self.table} changes its columns ({'; '.join(changes)}): it is "
              f"replaced by an empty table of the new layout until this load is published")
        empty.createOrReplace()

    def publish(self, expected_rows=None):
        """Make the loaded rows the table's contents. Returns their number."""
        rows = self.spark.table(self.staged).count()
        if expected_rows is not None and rows != expected_rows:
            raise RuntimeError(
                f"{self.table}: the load holds {rows} rows but {expected_rows} were written; "
                f"it is not published")
        self.spark.sql(f"CALL {self.catalog}.system.fast_forward("
                       f"'{self.identifier}', 'main', '{self.branch}')")
        self.started = self.created = False
        self._drop_branch()
        self.spark.catalog.refreshTable(self.table)
        return rows

    def abort(self):
        """Give the load up. The table keeps what it held before the load started."""
        if self.started:
            self._drop_branch()
        if self.created:
            # Made by this load and never published: every file in it was written here.
            try:
                self.spark.sql(f"DROP TABLE IF EXISTS {self.table} PURGE")
                print(f"  [ABORT] {self.table} was created by this load and is removed again")
            except Exception as exc:
                print(f"  [WARN] could not remove the unpublished table {self.table}: "
                      f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}")
        elif self.superseded is not None:
            print(f"  [ABORT] {self.table} is empty: its previous layout was replaced before "
                  f"the load. The previous rows are in the table history "
                  f"(VERSION AS OF {self.superseded})")
        elif self.started:
            kept = f"keeps its rows, now with {'; '.join(self.changes)}" if self.changes else "is unchanged"
            print(f"  [ABORT] {self.table} {kept}. The files this load wrote are no "
                  f"longer referenced; snapshot expiry removes them")
        self.started = self.created = False

    def _drop_branch(self):
        try:
            self.spark.sql(f"ALTER TABLE {self.table} DROP BRANCH IF EXISTS {self.branch}")
        except Exception as exc:
            print(f"  [WARN] could not drop branch {self.branch} of {self.table}: "
                  f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}")
