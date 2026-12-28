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
    """Replace all rows of the listed keys in a single snapshot, including empty groups. `key` is
    the name of a column, or of several that make the key together."""
    keys = [key] if isinstance(key, str) else list(key)
    ensure_table(spark, table, incoming.schema)
    additions = incoming.select(*keys, F.lit(False).alias("clearing"),
                                F.struct("*").alias("finding"))
    removals = groups.select(*keys).distinct().select(
        *keys, F.lit(True).alias("clearing"), F.lit(None).cast(incoming.schema).alias("finding"))
    view = "table_changes_" + uuid4().hex
    additions.unionByName(removals).createOrReplaceTempView(view)
    try:
        columns = ", ".join(f"`{c}`" for c in incoming.columns)
        values = ", ".join(f"s.finding.`{c}`" for c in incoming.columns)
        same = " AND ".join(f"t.`{k}` = s.`{k}`" for k in keys)
        spark.sql(f"""
            MERGE INTO {table} t USING {view} s ON s.clearing AND {same}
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


def quoted(column: str) -> str:
    return "`" + column.replace("`", "``") + "`"


def holds(stored, incoming) -> bool:
    """Whether a column of the stored type takes every value of the incoming type."""
    wide = widest([stored, incoming])
    return wide is not None and wide.simpleString() == stored.simpleString()


def changes_for(spark, table, df) -> list:
    """What has to be altered before `table` can take the rows of `df`: (column, clause of ALTER
    TABLE) for every column that is missing or too narrow.

    Spark casts what it writes to the type of the stored column: 0.5 becomes 0 in an integer
    column, without an error. So int is widened to bigint and float to double, in lists as well.
    Iceberg cannot change other types; there `df` is refused if it has a value that the cast
    would change."""
    stored = {name.lower(): kind for name, kind in stored_types(spark, spark.table(table)).items()}
    incoming, changes = stored_types(spark, df), []
    for name, kind in incoming.items():
        column, held = quoted(name), stored.get(name.lower())
        if held is None:
            changes.append((name, f"ADD COLUMN {column} {kind.simpleString()}"))
        elif holds(held, kind):
            continue
        elif widest([held, kind]) is not None:
            part, wide = column, kind
            while wide.typeName() == "array":
                part, wide = f"{part}.element", wide.elementType
            changes.append((name, f"ALTER COLUMN {part} TYPE {wide.simpleString()}"))
        else:
            value = F.col(column)
            clip = ["clip_id"] if "clip_id" in incoming else []
            altered = df.where(~value.eqNullSafe(value.cast(held).cast(kind))) \
                .select(*clip, value).first()
            if altered:
                raise ValueError(
                    f"{table}: column {name!r} holds {held.simpleString()}, but this batch "
                    f"has {kind.simpleString()} values that would change in it: {altered}")
    return changes


def frame(spark, rows, columns):
    """A DataFrame with these columns, {name: type}, from dicts. What a dict lacks is null."""
    exact = {"double": float, "bigint": int}
    return spark.createDataFrame(
        [tuple(None if row.get(name) is None else exact.get(kind, lambda value: value)(row[name])
               for name, kind in columns.items()) for row in rows],
        ", ".join(f"`{name}` {kind}" for name, kind in columns.items()))


def fit_table(spark, table, rows):
    """See to it that the table is there and can take these rows."""
    ensure_table(spark, table, rows.schema)
    for _, change in changes_for(spark, table, rows):
        print(f"  [LAYOUT] {table}: {change}")
        spark.sql(f"ALTER TABLE {table} {change}")


def land(spark, table, rows, key, groups=None):
    """Put `rows` in the place of those that `table` has for the same `key`, in one commit. All
    other rows stay as they are, and null in a column that only `rows` has. A column that only the
    table has is null in the new rows. The table is created if it is not there. `groups` has the
    keys whose rows are replaced, if some of them have no row any more."""
    fit_table(spark, table, rows)
    replace_groups(spark, table, rows, key, rows if groups is None else groups)


class StagedLoad:
    """Fill a table in several writes and publish them in one commit.

    The writes go to a branch of the table, which readers of the table do not see.
    `publish` then moves the table to the loaded rows with one fast-forward of its main
    branch (Iceberg's write-audit-publish flow), so a load that stops half-way leaves the
    rows of the table as they were. Nothing is deleted from a table that existed before
    the load: like any replaced data, the rows it supersedes stay in the table history.

    A table that does not exist yet is created empty first and removed again if the load
    fails.

    An Iceberg table has one set of columns for all of its branches. A column that a batch
    brings along, or that has to become wider, therefore changes at once, also for the rows
    that readers see meanwhile: a new column is NULL there, and a widened one keeps its
    values. A column that no batch had is removed when the load is published, and a column
    that the load added when it fails: an empty clip_id would otherwise pass for the real one.

    Iceberg cannot turn a column into one of an unrelated type, such as bigint into double.
    If the first batch needs that, the table is replaced by an empty one with the columns
    of that batch; it is then empty, never partial, until `publish`.
    """

    def __init__(self, spark, table, branch=LOAD_BRANCH):
        self.spark, self.table, self.branch = spark, table, branch
        self.catalog, self.identifier = table.split(".", 1)
        self.staged = f"{table}.branch_{branch}"
        self.started = False     # the branch exists and holds at least the first write
        self.created = False     # the table was made by this load and is not published yet
        self.published = False
        self.before = None       # snapshot that readers see until this load is published
        self.superseded = None   # snapshot that held the previous layout, if it was replaced
        self.added = []          # columns that a batch added
        self.widened = []        # type changes that a batch needed
        self.delivered = set()   # lower-case names of all columns that the batches had

    def write(self, df):
        """Add one batch to the load. The first one replaces the table's rows - on the branch."""
        if not self.started:
            self._prepare(df)
        batch = self._fit(df)
        if self.started:
            batch.writeTo(self.staged).append()
            return
        self.spark.sql(f"ALTER TABLE {self.table} CREATE OR REPLACE BRANCH {self.branch}")
        self.started = True
        batch.writeTo(self.staged).overwrite(F.lit(True))

    def _stored(self) -> dict:
        """{lower-case name: type} of the table's columns: Spark matches names without case."""
        types = stored_types(self.spark, self.spark.table(self.table))
        return {name.lower(): kind for name, kind in types.items()}

    def _current(self):
        """The snapshot that readers of the table see, or None without one."""
        self.spark.catalog.refreshTable(self.table)
        main = self.spark.sql(f"SELECT snapshot_id FROM {self.table}.refs WHERE name = 'main'").first()
        return main[0] if main else None

    def _prepare(self, df):
        """See to it that there is a table which can take the columns of the first batch."""
        empty = df.limit(0).writeTo(self.table).using("iceberg").tableProperty("format-version", "2")
        if not self.spark.catalog.tableExists(self.table):
            empty.create()
            self.created = True
        else:
            stored = self._stored()
            unlike = [f"{name}: {stored[name.lower()].simpleString()} -> {kind.simpleString()}"
                      for name, kind in stored_types(self.spark, df).items()
                      if name.lower() in stored and widest([stored[name.lower()], kind]) is None]
            if unlike:
                self.superseded = self._current()
                print(f"  [LAYOUT] {self.table} has columns whose type cannot be changed "
                      f"({'; '.join(unlike)}): it is replaced by an empty table of the new layout "
                      f"until this load is published")
                empty.createOrReplace()
        self.before = self._current()

    def _fit(self, df):
        """Give the table the columns that a batch needs (changes_for), and the batch those it lacks."""
        stored, had = self._stored(), {name.lower() for name in df.columns}
        self.delivered.update(had)
        for name, change in changes_for(self.spark, self.table, df):
            print(f"  [LAYOUT] {self.table}: {change}")
            if name.lower() not in stored:
                self.added.append(name)     # before it is there, for the answer can get lost
            self.spark.sql(f"ALTER TABLE {self.table} {change}")
            if name not in self.added:
                self.widened.append(change)
        for name, kind in stored.items():
            if name not in had:
                df = df.withColumn(name, F.lit(None).cast(kind))
        return df

    def publish(self, expected_rows=None):
        """Make the loaded rows the table's contents. Returns their number."""
        rows = self.spark.table(self.staged).count()
        if expected_rows is not None and rows != expected_rows:
            raise RuntimeError(
                f"{self.table}: the load holds {rows} rows but {expected_rows} were written; "
                f"it is not published")
        self.spark.sql(f"CALL {self.catalog}.system.fast_forward("
                       f"'{self.identifier}', 'main', '{self.branch}')")
        self.published, self.started, self.created = True, False, False
        self._drop_branch()
        self._drop_columns_of_no_batch()
        self.spark.catalog.refreshTable(self.table)
        return rows

    def abort(self):
        """Give the load up. The table keeps what it held before the load started."""
        if self.published:
            print(f"  [ABORT] {self.table} was loaded and published before the run stopped")
            return
        if self.started:
            self._drop_branch()
        try:
            changed = (self.started or self.added) and self._current() != self.before
            added = [name for name in self.added if name.lower() in self._stored()]
        except Exception as exc:
            print(f"  [WARN] {self.table} cannot be read and is left as it is: "
                  f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}")
            return
        if changed:
            print(f"  [ABORT] {self.table} has other rows than when this load began, so it is left as "
                  f"it is. The catalog may have published the load although its answer was lost")
        elif self.created:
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
        elif self.started or self.added or self.widened:
            left = list(self.widened)
            if added and not self._drop_columns(added, "added by this load, without a value"):
                left.append(f"the empty columns {', '.join(added)}")
            kept = f"keeps its rows, now with {'; '.join(left)}" if left else "is unchanged"
            print(f"  [ABORT] {self.table} {kept}. The files this load wrote are no "
                  f"longer referenced; snapshot expiry removes them")
        self.started = self.created = False

    def _drop_columns_of_no_batch(self):
        """Remove the columns that only the rows before this load had."""
        gone = [c for c in self.spark.table(self.table).columns if c.lower() not in self.delivered]
        if gone:
            self._drop_columns(gone, "in no file any more")

    def _drop_columns(self, names, why) -> bool:
        try:
            self.spark.sql(f"ALTER TABLE {self.table} DROP COLUMNS ({', '.join(map(quoted, names))})")
        except Exception as exc:
            print(f"  [WARN] {self.table}: could not remove {', '.join(names)} ({why}): "
                  f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}")
            return False
        print(f"  [LAYOUT] {self.table}: removed {', '.join(names)} ({why})")
        return True

    def _drop_branch(self):
        try:
            self.spark.sql(f"ALTER TABLE {self.table} DROP BRANCH IF EXISTS {self.branch}")
        except Exception as exc:
            print(f"  [WARN] could not drop branch {self.branch} of {self.table}: "
                  f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}")
