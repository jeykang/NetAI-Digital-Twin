"""Land the tables of a dataset in <dataset>_bronze, from the files that common_tables.py has written.

It runs where Spark and the catalogue are, reads nothing but <root>/.tables and replaces each table as a
whole. A table that an earlier load filled and this one has no rows for is emptied. Then come Silver and
Gold, as for NVIDIA's dataset:

    python -m nvidia_ingestion.pipeline --all --dataset synthetic --root /user_data/synthetic
"""
import argparse
import json
import os
from typing import Dict

from .config import NvidiaPipelineConfig, add_dataset_options, build_spark_session, create_namespaces, dataset_config
from .register_bronze import check_catalog


def load(spark, config: NvidiaPipelineConfig) -> Dict[str, int]:
    """{table: rows} of what was landed."""
    dataset, folder = config.nvidia.dataset, os.path.join(config.nvidia.source_path, ".tables")
    again = f"python -m nvidia_ingestion.common_tables{config.nvidia.options} writes them, on the host"
    try:
        with open(os.path.join(folder, "tables.json"), encoding="utf-8") as fh:
            about = json.load(fh)
    except FileNotFoundError as error:
        raise SystemExit(f"{folder} has no complete set of tables: {again}") from error
    if about["dataset"] != dataset:
        raise SystemExit(f"{folder} holds the tables of {about['dataset']}, not of {dataset}")
    tables, landed = {}, {}
    for table, count in about["tables"].items():
        full = f"{config.spark_catalog_name}.{config.nvidia.namespace_bronze}.{table}"
        if count:
            tables[full] = spark.read.parquet(f"file://{folder}/{table}")
            if tables[full].count() != count:
                raise SystemExit(f"{folder}/{table} has {tables[full].count():,} rows and not {count:,}, so something "
                                 f"changed it. Nothing was landed: {again}")
        elif spark.catalog.tableExists(full):
            tables[full] = None
    for full, rows in tables.items():
        if rows is None:
            spark.sql(f"DELETE FROM {full}")
        else:
            rows.writeTo(full).using("iceberg").tableProperty("format-version", "2").createOrReplace()
        landed[full.rsplit(".", 1)[1]] = count = spark.table(full).count()
        print(f"  [DONE] {full}: {count:,} rows", flush=True)
    if about["not_loaded"]:
        some = ", ".join(list(about["not_loaded"])[:5])
        print(f"  [WARN] {len(about['not_loaded']):,} clip(s) could not be loaded and have no ego motion. Silver leaves "
              f"them out: {some}{', ...' if len(about['not_loaded']) > 5 else ''} (reasons in {folder}/tables.json)")
    return landed


def run_load(config: NvidiaPipelineConfig) -> Dict[str, int]:
    spark = build_spark_session(config, app_name=f"{config.nvidia.dataset}-bronze")
    try:
        create_namespaces(spark, config)
        landed = load(spark, config)
        check_catalog(spark, config)
        return landed
    finally:
        spark.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_dataset_options(parser)
    options = parser.parse_args()
    run_load(dataset_config(options.dataset, options.root))
