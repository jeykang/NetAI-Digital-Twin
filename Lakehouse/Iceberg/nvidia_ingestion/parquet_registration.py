"""Register immutable external Parquets by their original URI in one table publication."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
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


def _reader(spark):
    # The paths are exact. Without this option Spark takes [ and { in them for patterns.
    return spark.read.option("__globPaths__", "false")


def _files(spark, sources) -> list[str]:
    """The files of a selection. A folder stands for the files that lie directly in it."""
    files = [_uri(path) for s in sources if not isinstance(s, str) for path in s]
    folders = [_uri(s) for s in sources if isinstance(s, str)]
    if folders:
        # With a schema given, Spark lists the files and does not open one to find it.
        listed = _reader(spark).schema("unused int").parquet(*folders).inputFiles()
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
        rows = _reader(spark).schema(StructType(fields)).parquet(*files[i:i + 1000]).selectExpr(
            "input_file_name() AS file",
            *(f"exists({c}, x -> x IS NOT NULL) AS v{n}" if f.dataType.typeName() == "array"
              else f"{c} IS NOT NULL AS v{n}" for n, (c, f) in enumerate(zip(columns, fields))))
        examples = rows.selectExpr(
            *(f"max(file) FILTER (WHERE v{n})" for n in range(len(fields)))).first()
        found.update((f.name, unquote(file)) for f, file in zip(fields, examples) if file)
    return found


def common_schema(spark, table, files):
    """One schema that all the files can be read with, as a Spark StructType.

    A table finds its columns in the files by name and has one type for each. A column that
    a file lacks is NULL there. But a column that the table lacks is never read, and a file
    that stores another type than the table expects gives errors or wrong values. The files
    of a table are therefore compared before the first one is imported: the table gets the
    columns of all of them, each in the widest type found. Raises ValueError when two files
    hold values of types that do not combine.
    """
    from pyspark.sql.types import StructField, StructType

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
            parts.append((_reader(spark).parquet(same[0]).schema, same))
        except Exception as exc:
            raise ValueError(f"{table}: Spark cannot read the columns of {same[0]}") from exc

    stored = {}                      # column -> {type: one of the files that store it so}
    for schema, same in parts:
        for field in schema:
            stored.setdefault(field.name, {}).setdefault(field.dataType, same[0])
    unlike = [name for name, types in stored.items() if widest(types) is None]
    # A column without a single value fits any type. Its own type means nothing: pandas
    # stores it as int, whatever the column holds in the other files.
    used = {name: {} for name in unlike}
    for schema, same in parts if unlike else ():
        fields = [field for field in schema if field.name in used]
        for name, file in _files_with_values(spark, same, fields).items():
            used[name].setdefault(schema[name].dataType, file)
    for name in unlike:
        types, first = used[name], next(iter(stored[name]))
        if types and widest(types) is None:
            raise ValueError(
                f"{table}: column {name!r} is stored as "
                + " and as ".join(f"{t.simpleString()} in {file}" for t, file in types.items())
                + ". One table cannot hold both: Iceberg reads int as bigint and float as double, "
                  "but no other types as each other. The table was not changed.")
        used[name] = types or {first: stored[name][first]}
        is_list = widest(used[name]).typeName() == "array"
        for kind, file in stored[name].items():
            if (kind.typeName() == "array") != is_list:
                print(f"  [WARN] {table}: column {name!r} is stored as {kind.simpleString()}, without "
                      f"a value, in {file}. Iceberg cannot read that as "
                      f"{widest(used[name]).simpleString()}: queries of this column will fail")
    return StructType([StructField(name, widest(used.get(name, types)))
                       for name, types in stored.items()])


def register_batches(spark, full_table, first, remaining=(), append=None) -> int:
    """Stage all imports using the same catalog transaction as Spark's atomic RTAS."""
    batches = [first, *remaining]
    schema = spark._jsparkSession.parseDataType(
        common_schema(spark, full_table, _files(spark, batches)).json())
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
