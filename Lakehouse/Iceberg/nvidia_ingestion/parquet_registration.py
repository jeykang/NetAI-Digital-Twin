"""Register immutable external Parquets by their original URI in one table publication."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from functools import partial, reduce
from pathlib import Path
from urllib.parse import unquote

# Spark column types, narrow to wide. When a table column has the wide one, Iceberg reads
# the narrow ones from the data files as well. A file that declares 8- or 16-bit integers is
# the exception: its default reader fails on it below a bigint column.
WIDENING = (("byte", "short", "integer"), ("integer", "long"), ("float", "double"))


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


def widest(types):
    """The one of these Spark types that can stand for all of them, or None (see WIDENING)."""
    types = list(types)
    if len({t.simpleString() for t in types}) == 1:
        return types[0]
    for order in WIDENING:
        if all(t.typeName() in order for t in types):
            return max(types, key=lambda t: order.index(t.typeName()))
    if all(t.typeName() == "array" for t in types):
        element = widest(t.elementType for t in types)
        return element and type(types[0])(element)
    return None


def _exact(paths) -> list[str]:
    # Spark takes [ and { in a path for a pattern. Its option to switch that off (__globPaths__)
    # reads all the files once more for every path that holds such a character (Spark 3.5.5).
    return [re.sub(r"([\\{}\[\]*?])", r"\\\1", path) for path in paths]


def _files(spark, sources) -> list[str]:
    """The files of a selection. A folder stands for the files that lie directly in it."""
    files = [_uri(path) for s in sources if not isinstance(s, str) for path in s]
    folders = [_uri(s) for s in sources if isinstance(s, str)]
    if folders:
        # With a schema given, Spark lists the files and does not open one to find it.
        listed = spark.read.schema("unused int").parquet(*_exact(folders)).inputFiles()
        files += map(unquote, listed)
    if not files:
        raise FileNotFoundError(f"no Parquet files in {', '.join(folders)}")
    return sorted(files)


def _files_with_values(spark, files, fields) -> dict:
    """{column: one of the files that has a value in it}, for the columns that have one."""
    from pyspark.sql.types import StructType

    found = {}
    for i in range(0, len(files), 1000):
        fields = [f for f in fields if f.name not in found]
        if not fields:
            break
        columns = ["`" + f.name.replace("`", "``") + "`" for f in fields]
        rows = spark.read.schema(StructType(fields)).parquet(*_exact(files[i:i + 1000])).selectExpr(
            "input_file_name() AS file",
            *(f"exists({c}, x -> x IS NOT NULL) AS v{n}" if f.dataType.typeName() == "array"
              else f"{c} IS NOT NULL AS v{n}" for n, (c, f) in enumerate(zip(columns, fields))))
        examples = rows.selectExpr(
            *(f"max(file) FILTER (WHERE v{n})" for n in range(len(fields)))).first()
        found.update((f.name, unquote(file)) for f, file in zip(fields, examples) if file)
    return found


def layouts(spark, table, files) -> list:
    """[(Spark schema, the files that have it)]: the files, sorted by the columns they store."""
    jvm, conf = spark._jvm, spark._jsc.hadoopConfiguration()
    path, reader = jvm.org.apache.hadoop.fs.Path, jvm.org.apache.parquet.hadoop.ParquetFileReader
    columns_only = jvm.org.apache.parquet.format.converter.ParquetMetadataConverter.SKIP_ROW_GROUPS

    def layout(file):
        return reader.readFooter(conf, path(file), columns_only).getFileMetaData().getSchema().toString()

    alike = {}                       # layout -> the files that have it
    with ThreadPoolExecutor(16) as pool:
        for file, columns in zip(files, pool.map(layout, files)):
            alike.setdefault(columns, []).append(file)
    parts = []                       # (Spark schema, the files that have it)
    for same in alike.values():
        try:
            parts.append((spark.read.parquet(*_exact(same[:1])).schema, same))
        except Exception as exc:
            raise ValueError(f"{table}: Spark cannot read the columns of {same[0]}") from exc
    return parts


def spellings(parts) -> dict:
    """{lower-case name: the ways in which the files spell this column}, the first one first.
    To Spark, Width and width are the same column."""
    names = {}
    for schema, _ in parts:
        for name in schema.names:
            names.setdefault(name.lower(), {})[name] = None
    return {name: list(ways) for name, ways in names.items()}


def common_schema(spark, table, parts):
    """One schema for all the files of a table, as a Spark StructType: the columns of all of
    them, each in the widest type found and under its first spelling. `parts` comes from
    `layouts`. Raises ValueError when two files hold values of types that do not combine.
    """
    from pyspark.sql.types import StructField, StructType

    stored = {}                      # lower-case name -> {type: one of the files that store it so}
    for schema, same in parts:
        for field in schema:
            stored.setdefault(field.name.lower(), {}).setdefault(field.dataType, same[0])
    unlike = [name for name, types in stored.items() if widest(types) is None]
    # A column without a single value fits any type. Its own type means nothing: pandas
    # stores it as int, whatever the column holds in the other files.
    used = {name: {} for name in unlike}
    for schema, same in parts if unlike else ():
        fields = [field for field in schema if field.name.lower() in used]
        for name, file in _files_with_values(spark, same, fields).items():
            used[name.lower()].setdefault(schema[name].dataType, file)
    first = {name: ways[0] for name, ways in spellings(parts).items()}
    for name in unlike:
        types, any_type = used[name], next(iter(stored[name]))
        if types and widest(types) is None:
            raise ValueError(
                f"{table}: column {first[name]!r} is stored as "
                + " and as ".join(f"{t.simpleString()} in {file}" for t, file in types.items())
                + ". One table cannot hold both: Iceberg reads int as bigint and float as double, "
                  "but no other types as each other. The table was not changed.")
        used[name] = types or {any_type: stored[name][any_type]}
    return StructType([StructField(first[name], widest(used.get(name, types)))
                       for name, types in stored.items()])


def read_parquet_files(spark, table, files):
    """The rows of all the files as one DataFrame, with the columns of `common_schema`. Spark's
    own reader takes the columns of one of the files and expects them in every other."""
    from pyspark.sql import functions as F

    parts = layouts(spark, table, _files(spark, [files]))
    common, frames = common_schema(spark, table, parts), []
    for own, same in parts:
        columns, fields = [], {field.name.lower(): field for field in own}
        for field in common:
            value, kind, held = F.lit(None), field.dataType, fields.get(field.name.lower())
            if held:
                column, stored = F.col("`" + held.name.replace("`", "``") + "`"), held.dataType
                if widest([stored, kind]) == kind:
                    value = column
                # any other type: these files have no value in the column, at most empty lists
                elif stored.typeName() == kind.typeName() == "array":
                    value = F.transform(column, lambda _: F.lit(None))
            columns.append(value.cast(kind).alias(field.name))
        frames.append(spark.read.parquet(*_exact(same)).select(*columns))
    return reduce(lambda a, b: a.unionAll(b), frames)


def register_batches(spark, full_table, first, remaining=(), append=None) -> int:
    """Stage all imports using the same catalog transaction as Spark's atomic RTAS.

    A table finds its columns in the files by name and has one type for each. A column that
    a file lacks is NULL there. But a column that the table lacks is never read, and a file
    that stores another type than the table expects gives errors or wrong values. The files
    are therefore compared before the first one is imported (`common_schema`).
    """
    batches = [first, *remaining]
    parts = layouts(spark, full_table, _files(spark, batches))
    common, names = common_schema(spark, full_table, parts), spellings(parts)
    for own, same in parts:
        for field in own:
            kind = common[names[field.name.lower()][0]].dataType
            if (field.dataType.typeName() == "array") != (kind.typeName() == "array"):
                print(f"  [WARN] {full_table}: column {field.name!r} is stored as "
                      f"{field.dataType.simpleString()}, without a value, in {same[0]}. Iceberg "
                      f"cannot read that as {kind.simpleString()}: queries of this column will fail")
    schema = spark._jsparkSession.parseDataType(common.json())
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
        # Iceberg finds the columns of a file by name, exactly as they are spelled here
        mapping = json.loads(iceberg.mapping.NameMappingParser.toJson(
            iceberg.mapping.MappingUtil.create(table.schema())))
        for column in mapping:
            column["names"] = names[column["names"][0].lower()]
        table.updateProperties().set("schema.name-mapping.default", json.dumps(mapping)).commit()
        add_parquet_files(spark, table, first)
        append_batch = append or partial(add_parquet_files, spark)
        for batch in batches[1:]:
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
