"""Atomic updates of an Iceberg table: a subset of its rows, or a load of several writes."""
from uuid import uuid4

from pyspark.sql import functions as F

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


def layout_changes(spark, current, incoming):
    """Columns that differ between two DataFrames once both are stored in Iceberg.

    Compared as Iceberg holds them (it has no 8- or 16-bit integers, for one), so a
    column is not reported as changed only because the table widened it. Column order
    and nullability are not part of the layout: writes match columns by name.
    """
    util = spark._jvm.org.apache.iceberg.spark.SparkSchemaUtil

    def stored(df):
        fields = util.convert(util.convert(df._jdf.schema())).fields()
        return {f.name(): f.dataType().simpleString() for f in fields}

    old, new = stored(current), stored(incoming)
    return ([f"{c} removed" for c in old if c not in new]
            + [f"{c} added" for c in new if c not in old]
            + [f"{c}: {old[c]} -> {new[c]}" for c in old if c in new and old[c] != new[c]])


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
    """

    def __init__(self, spark, table, branch=LOAD_BRANCH):
        self.spark, self.table, self.branch = spark, table, branch
        self.catalog, self.identifier = table.split(".", 1)
        self.staged = f"{table}.branch_{branch}"
        self.started = False     # the branch exists and holds at least the first write
        self.created = False     # the table was made by this load and is not published yet
        self.superseded = None   # snapshot that held the previous layout, if it was replaced

    def write(self, df):
        """Add one batch to the load. The first one replaces the table's rows - on the branch."""
        if self.started:
            df.writeTo(self.staged).append()
            return
        self._prepare(df)
        self.spark.sql(f"ALTER TABLE {self.table} CREATE OR REPLACE BRANCH {self.branch}")
        self.started = True
        df.writeTo(self.staged).overwrite(F.lit(True))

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
            print(f"  [ABORT] {self.table} is unchanged. The files this load wrote are no "
                  f"longer referenced; snapshot expiry removes them")
        self.started = self.created = False

    def _drop_branch(self):
        try:
            self.spark.sql(f"ALTER TABLE {self.table} DROP BRANCH IF EXISTS {self.branch}")
        except Exception as exc:
            print(f"  [WARN] could not drop branch {self.branch} of {self.table}: "
                  f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}")
