import pytest

from nvidia_ingestion.catalog_errors import is_absent, is_not_found

from .contracts import expect


class SparkError(Exception):
    """The two methods of a PySpark AnalysisException that are read."""

    def __init__(self, message, error_class=None, parameters=None):
        super().__init__(message)
        self._class, self._parameters = error_class, parameters

    def getErrorClass(self):
        return self._class

    def getMessageParameters(self):
        return self._parameters


def not_found(relation):
    return SparkError(f"[TABLE_OR_VIEW_NOT_FOUND] The table or view {relation} cannot be found.",
                      "TABLE_OR_VIEW_NOT_FOUND", {"relationName": relation})


def test_only_the_missing_object_itself_counts_as_absent():
    name = "iceberg.nvidia_silver.Clip"
    expect(is_absent(not_found("`iceberg`.`nvidia_silver`.`Clip`"), name), "a missing view")
    expect(is_absent(SparkError("[SCHEMA_NOT_FOUND] ...", "SCHEMA_NOT_FOUND",
                                {"schemaName": "`iceberg`.`nvidia_silver`"}), name),
           "a missing namespace")
    expect(is_absent(Exception("NoSuchNamespaceException: Namespace does not exist"), name),
           "a Java error without parameters")

    below = not_found("`iceberg`.`nvidia_silver`.`quality_report`")
    expect(is_not_found(below) and not is_absent(below, name),
           "a view whose underlying table is gone exists: it is broken, not absent")
    expect(not is_absent(not_found("`iceberg`.`nvidia_silver`.`clip`"), name),
           "Polaris tells Clip from clip")
    for other in (SparkError("Connection refused"), TimeoutError("read timed out"),
                  SparkError("Forbidden: principal has no TABLE_READ_DATA", None, None)):
        expect(not is_not_found(other) and not is_absent(other, name), f"{other!r}")


def test_names_with_dots_and_backticks_are_compared_part_by_part():
    error = not_found("`cat`.`odd.ns`.`a``b`")
    expect(is_absent(error, "cat.`odd.ns`.`a``b`"), "the same name")
    expect(not is_absent(error, "cat.odd.ns.`a``b`"), "another namespace")


def test_a_real_spark_error_is_read(local_spark):
    AnalysisException = pytest.importorskip("pyspark.errors").AnalysisException
    local_spark.range(1).createOrReplaceTempView("catalog_errors_base")
    local_spark.sql("CREATE OR REPLACE TEMP VIEW catalog_errors_view AS "
                    "SELECT * FROM catalog_errors_base")
    try:
        with pytest.raises(AnalysisException) as absent:
            local_spark.table("catalog_errors_nope").schema
        expect(is_absent(absent.value, "catalog_errors_nope"), "a table that was never made")
        local_spark.catalog.dropTempView("catalog_errors_base")
        with pytest.raises(AnalysisException) as broken:
            local_spark.table("catalog_errors_view").schema
        expect(is_not_found(broken.value) and not is_absent(broken.value, "catalog_errors_view"),
               f"a view over a dropped one: {broken.value}")
    finally:
        local_spark.catalog.dropTempView("catalog_errors_view")
