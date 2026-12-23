"""Silver and Gold views that Trino reads as well as Spark.

An Iceberg view keeps its query as SQL text, one text per dialect. Spark stores a text
for the dialect ``spark`` and nothing else (Iceberg 1.8.1, ``SparkCatalog.createView``
and ``replaceView``), and Trino refuses a view that has no text for ``trino``
(Trino 479, ``TrinoRestCatalog.getView``)::

    Cannot read unsupported dialect 'spark' for view 'nvidia_gold.camera'

The query layer of the stack (Trino, and Superset through it) could therefore read
the tables but neither Silver nor Gold, which are views. ``ViewWriter`` runs the usual
``CREATE OR REPLACE VIEW`` and then commits a view version that carries the query in
both dialects.

The two texts are rendered from one description of the query, a function of the
dialect, because they are not the same text:

* the catalog has one name in Spark (``SPARK_CATALOG_NAME``) and one in Trino (the
  file name of its properties file, ``TRINO_CATALOG_NAME``);
* Trino quotes a name with double quotes. Both texts name every column, because a view
  finds its columns by position (see ``CatalogViews.wrong_name``);
* a bare ``0.9740000418957325`` is a DECIMAL in both engines. Spark converts it to
  the DOUBLE it is compared with exactly. Trino 479 divides two rounded numbers
  (``DecimalConversions.shortDecimalToDouble``) and arrives at
  ``0.9740000418957324``. A Gold threshold is the score of a clip, so with the bare
  number the clip that sits on the threshold can be in Gold for one engine and not
  for the other. The Trino text writes ``DOUBLE '0.9740000418957325'``.

Spark's own ``CREATE OR REPLACE VIEW`` then meets a view with two dialects on the
next run and replaces it with a version that has one. Iceberg refuses a replacement
that loses a dialect unless the view allows it (``ViewMetadata.checkIfDialectIsDropped``),
so the statement sets that property. Between the statement and the commit that
follows it the view has its Spark text only: Trino answers with the error above for
that moment, never with the query of the previous run.

Nothing here imports Spark: the module is read by tests that run without it.
"""

from __future__ import annotations

import math
import re
from typing import Any, Callable, Dict, List, Optional, Set

# View property (Iceberg ``ViewProperties.REPLACE_DROP_DIALECT_ALLOWED``, default false).
DROP_DIALECT_ALLOWED = "replace.drop-dialect.allowed"
# The two programs that make Silver views
REBUILD_SILVER = ("python -m nvidia_ingestion.nvidia_runner silver, or python -m nvidia_ingestion.pipeline "
                  "--silver for the views with a capital letter")


class NotForTrino(ValueError):
    """The query cannot be written for Trino."""


def _parts(name: str) -> List[str]:
    """``cat.ns.Name`` -> ``[cat, ns, Name]``; each part may be in backquotes."""
    return [part.strip("`") for part in name.split(".")]


class SparkText:
    """Renders the pieces of a query as the pipeline has always written them for Spark."""

    dialect = "spark"

    def table(self, name: str) -> str:
        return name

    def column(self, name: str) -> str:
        return "`" + name.replace("`", "``") + "`"

    def double(self, value: Optional[float]) -> str:
        return "NULL" if value is None else str(value)


class TrinoText:
    """Renders the same pieces for Trino."""

    dialect = "trino"

    def __init__(self, spark_catalog: str, trino_catalog: str):
        self.spark_catalog = spark_catalog
        self.trino_catalog = trino_catalog

    def table(self, name: str) -> str:
        parts = _parts(name)
        if len(parts) != 3:
            # Trino addresses catalog.schema.table, with one level of schema
            raise NotForTrino(f"{name} is not a catalog.namespace.name")
        if parts[0] != self.spark_catalog:
            raise NotForTrino(
                f"{name} is outside {self.spark_catalog}, the catalog shared with Trino")
        parts[0] = self.trino_catalog
        return ".".join(self.column(part) for part in parts)

    def column(self, name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    def double(self, value: Optional[float]) -> str:
        if value is None:
            return "NULL"
        value = float(value)
        if not math.isfinite(value):
            raise NotForTrino(f"{value} is not a number to compare with")
        return f"DOUBLE '{value!r}'"


def error_line(error: BaseException) -> str:
    """One line on why a catalog call failed (a Java error prints its stack otherwise)."""
    java = getattr(error, "java_exception", None)
    text = java.toString() if java is not None else f"{type(error).__name__}: {error}"
    return " ".join(str(text).split())[:300]


class CatalogViews:
    """The Iceberg views that the catalogs of a Spark session keep."""

    def __init__(self, spark):
        self.spark = spark
        self._plugins: Dict[str, Any] = {}
        self._no_view_api: Dict[str, str] = {}              # catalog -> why it has none

    def _plugin(self, catalog: str):
        """The Spark plugin of `catalog` if it keeps Iceberg views, else None.

        Only looked at, never required: a session without a JVM handle, a catalog of
        another kind (the session catalog keeps Spark's own views) and an unknown
        catalog all answer None, with the reason in ``_no_view_api``, and the
        statement that follows behaves as it always has.
        """
        if catalog not in self._plugins:
            plugin = None
            try:
                manager = self.spark._jsparkSession.sessionState().catalogManager()
                candidate = manager.catalog(catalog)
                if any(m.getName() == "loadView" for m in candidate.getClass().getMethods()):
                    plugin = candidate
                else:
                    self._no_view_api[catalog] = f"catalog {catalog} keeps no Iceberg views"
            except Exception as e:
                self._no_view_api[catalog] = (
                    f"the view API of catalog {catalog} is out of reach: {error_line(e)}")
            self._plugins[catalog] = plugin
        return self._plugins[catalog]

    def _identifier(self, view: str):
        """(Spark's plugin of the catalog, the name of the view in it)"""
        catalog, namespace, name = _parts(view)
        jvm = self.spark._jvm
        levels = self.spark.sparkContext._gateway.new_array(jvm.java.lang.String, 1)
        levels[0] = namespace
        return self._plugin(catalog), jvm.org.apache.spark.sql.connector.catalog.Identifier.of(levels, name)

    def _load(self, view: str):
        """The Iceberg view object (org.apache.iceberg.view.View) behind `view`."""
        plugin, identifier = self._identifier(view)
        return plugin.loadView(identifier).view()

    def dialects(self, view: str) -> Dict[str, str]:
        """dialect -> SQL text of the current version of `view`."""
        return {r.dialect(): r.sql()
                for r in self._load(view).currentVersion().representations()}

    def wrong_name(self, view: str) -> Optional[str]:
        """Which column of `view` shows the values of another one, or None. A name that
        belongs to a table, or to nothing, gives None as well.

        A view runs its text again on every read, and Spark gives the results the names of
        its columns by position. Views of earlier releases were written with SELECT *. When
        the table behind such a view gets another column, or its columns in another order,
        the names move to other values, without an error in Spark. (Trino compares the
        names and refuses the view.)
        """
        if self._plugin(_parts(view)[0]) is None:
            return None
        plugin, identifier = self._identifier(view)
        if not plugin.viewExists(identifier):
            return None
        stored = plugin.loadView(identifier).view()
        text = stored.sqlFor(SparkText.dialect)
        # the names that the query returned when the view was made (Iceberg, SparkView)
        names = stored.properties().get("spark.query-column-names")
        if text.dialect() != SparkText.dialect or names is None:
            return None
        query, width, clip = text.sql(), stored.schema().columns().size(), None
        try:
            now = self.spark.sql(f"SELECT * FROM ({query})").columns
            if "input_file_name()" in query and len(now) == width:
                clip = self._stored_clip(query)
        except Exception:
            return None                 # reading the view fails as well, and says why
        if len(now) < width:
            return None
        if ",".join(now[:width]).lower() != names.lower():
            was, shown = next(((a, b) for a, b in zip(names.split(","), now) if a.lower() != b.lower()),
                              (names, ",".join(now)))
            return f"its column {was} shows the values of {shown}"
        if clip and clip.stored not in clip.file:
            return "its column clip_id shows ids from the names of files that are not named after clips"
        return None

    def _stored_clip(self, query: str):
        """One row of the table below a Silver view that takes clip_id from the names of the
        files: the clip that the table stores itself, if it does, and the name of the row's file.

        Registered files are named after their clip. A copying load stores the clip and writes
        files of its own, with other ids in their names. (An older text, with SELECT *, returns
        the stored clip as well then, and that is the one its view shows.)
        """
        rows = self.spark.table(re.search(r"\bFROM\s+(\S+)", query)[1])
        if "clip_id" not in rows.columns:
            return None
        return rows.where("clip_id IS NOT NULL").selectExpr(
            "clip_id AS stored", "input_file_name() AS file").first()

    def rightly_named(self, view: str) -> str:
        """`view` itself, for a program that is about to read it. Raises RuntimeError when it
        shows the values of one column under the name of another."""
        why = self.wrong_name(view)
        if why:
            raise RuntimeError(
                f"{view} was made when the table below it had other columns: {why}. "
                f"Build Silver again first ({REBUILD_SILVER})")
        return view


class ViewWriter(CatalogViews):
    """Creates or replaces views of one Spark catalog so that Trino reads them too.

    ``select`` describes the query once, as a function of the dialect it is written
    for: ``dialect.table("cat.ns.Name")`` gives the name of a table or view,
    ``dialect.column("name")`` that of a column, and ``dialect.double(x)`` a number to
    compare a DOUBLE column with.

    A view gets its Spark text first, in the statement that has always created it,
    and nothing that goes wrong after that statement is an error of the run: Spark
    reads the view either way. A view that could not be given its Trino text is named
    in ``spark_only`` with the reason, and in the output.
    """

    def __init__(self, spark, config):
        super().__init__(spark)
        self.spark_catalog: str = config.spark_catalog_name
        self.trino_catalog: str = config.trino_catalog      # "" when switched off
        self.written: List[str] = []                        # views with both texts
        self.spark_only: Dict[str, str] = {}                # view -> why Trino cannot read it
        self._told: Set[str] = set()                        # catalogs whose reason is printed

    def _add_text(self, view: str, dialect: str, sql: str) -> None:
        """Commit a version of `view` that has `sql` for `dialect` next to its Spark text."""
        jview = self._load(view)
        version = jview.currentVersion()
        spark_text = jview.sqlFor(SparkText.dialect)
        if spark_text.dialect() != SparkText.dialect:
            raise RuntimeError(f"no Spark text to keep, found {spark_text.dialect()}")
        (jview.replaceVersion()
              .withSchema(jview.schema())
              .withDefaultNamespace(version.defaultNamespace())
              .withDefaultCatalog(version.defaultCatalog())
              .withQuery(spark_text.dialect(), spark_text.sql())
              .withQuery(dialect, sql)
              .commit())

    # -- writing ---------------------------------------------------------------

    def _trino_sql(self, view: str, select: Callable[[Any], str]) -> Optional[str]:
        """The query for Trino, or None (with the reason noted) when there is none to store."""
        trino = TrinoText(self.spark_catalog, self.trino_catalog)
        try:
            trino.table(view)       # the view itself has to be where Trino looks
            sql = select(trino)
        except NotForTrino as e:
            self.spark_only[view] = str(e)
            return None
        catalog = _parts(view)[0]
        if self._plugin(catalog) is None:
            self.spark_only[view] = self._no_view_api[catalog]
            return None
        return sql

    def create_or_replace(self, view: str, select: Callable[[Any], str]) -> bool:
        """CREATE OR REPLACE VIEW `view` AS `select(dialect)`.

        The statement fails as it always has (the error is the caller's). Returns
        True when the view carries the query for Trino as well.
        """
        self.spark_only.pop(view, None)
        if view in self.written:
            self.written.remove(view)
        trino_sql = self._trino_sql(view, select) if self.trino_catalog else None
        allow = f" TBLPROPERTIES ('{DROP_DIALECT_ALLOWED}' = 'true')" if trino_sql else ""
        self.spark.sql(f"CREATE OR REPLACE VIEW {view}{allow} AS {select(SparkText())}")
        if trino_sql is None:
            self._warn(view)
            return False
        try:
            self._add_text(view, TrinoText.dialect, trino_sql)
        except Exception as e:
            self.spark_only[view] = error_line(e)
            self._warn(view)
            return False
        self.written.append(view)
        return True

    def _warn(self, view: str) -> None:
        """Say why `view` has no text for Trino: once for a whole catalog without a
        view API, where every view has the same reason, else for the view."""
        reason = self.spark_only.get(view)
        if reason is None:
            return                  # switched off: report() says so
        catalog = _parts(view)[0]
        if reason != self._no_view_api.get(catalog):
            print(f"  [WARN] {view}: no query text for Trino ({reason})")
        elif catalog not in self._told:
            self._told.add(catalog)
            print(f"  [WARN] no query text for Trino in the views of this run: {reason}")

    def report(self) -> None:
        """One line on what Trino can read of the views written so far."""
        if not self.trino_catalog:
            print("  [INFO] TRINO_CATALOG_NAME is off: these views carry their query for "
                  "Spark only, and Trino cannot read them")
            return
        total = len(self.written) + len(self.spark_only)
        line = (f"  [INFO] {len(self.written)} of {total} views carry their query for Trino "
                f"as well (catalog name there: {self.trino_catalog})")
        if self.spark_only:
            line += "; Trino cannot read " + ", ".join(sorted(self.spark_only))
        print(line)


def warn_of_misnamed_views(spark, config, silver: bool = True) -> None:
    """Name the Silver and Gold views that have to be built again after the tables below
    them changed. For the end of a load; `silver=False` at the end of a Silver build."""
    views, layers = CatalogViews(spark), {"Gold": config.nvidia.namespace_gold}
    if silver:
        layers = {"Silver": config.nvidia.namespace_silver, **layers}
    if views._plugin(config.spark_catalog_name) is None:
        return
    found = {}
    for layer, name in layers.items():
        namespace = f"{config.spark_catalog_name}.{name}"
        try:
            # (namespace, name, isTemporary)
            for row in spark.sql(f"SHOW VIEWS IN {namespace}").collect():
                view = f"{namespace}.{row[1]}"
                why = None if len(row) > 2 and row[2] else views.wrong_name(view)
                if why:
                    found[view] = why
        except Exception as e:
            print(f"  [WARN] the views in {namespace} were not compared with their tables: {error_line(e)}")
        if found:
            break                       # Gold is built again after Silver in any case
    if found:
        again = f"Silver again ({REBUILD_SILVER}), then Gold" if layer == "Silver" else "Gold again"
        print("  [WARN] The tables below these views have other columns than when the views were made. "
              "Spark now shows values under the wrong names:")
        for view, why in sorted(found.items()):
            print(f"           {view}: {why}")
        print(f"         Build {again}.")
