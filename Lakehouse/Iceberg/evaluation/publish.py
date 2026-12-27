#!/usr/bin/env python3
"""Land evaluation results in Iceberg, next to the curation scores.

Kept separate from the harness on purpose: `run_eval.py` has no Spark dependency
and runs anywhere, which matters because the eval pipeline is meant to be
consumable by people who do not run this lakehouse. Publishing is the optional
step for people who do.

    python publish.py .results_constant_velocity.parquet --run-id nightly-2026-08-11

Table: <catalog>.eval.policy_runs — one row per (run_id, policy, clip_id), so
successive runs of the same policy accumulate rather than overwrite, and a run can
be joined against nvidia_gold.clip_scores on clip_id to ask the question the
lakehouse exists to answer: does this policy do worse on the clips we curated as
hard?

Publishing under a run_id that the table already has for the policy, as a retried job
does, replaces those rows and no others. So give each part of a run that was evaluated in
several parts a run_id of its own; they can be published at the same time.
`evaluator_version` says by which rules a row was scored: compare rows of one version only.
Rows published before the evaluator wrote that column have null there, which stands for
version 1. `evaluated_at` and `code_sha` are from the run itself. For result files from before
2026-12-27, which do not have them, they are from the moment of publishing.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

NAMESPACE = os.environ.get("EVAL_NS", "eval")
TABLE = "policy_runs"
# Iceberg notes the smallest and largest value of a column in each file, of a text only the
# first 16 characters. Run ids that begin alike would look the same, and of two jobs that
# publish at the same time one would fail.
WHOLE_RUN_ID = ("write.metadata.metrics.column.run_id", "full")
# What Spark and Iceberg say when another job has just created the table, added the same column
# or changed the table's metadata.
OVERTAKEN = ("already exists", "ALREADY_EXISTS", "CommitFailedException")


def _git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"],
                                       stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        return "unknown"


def build_spark(app="eval-publish"):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    from kaist_ingestion.config import CatalogConfig, StorageConfig
    from pyspark.sql import SparkSession

    storage, cat = StorageConfig(), CatalogConfig()
    c = "iceberg"
    b = (SparkSession.builder.appName(app)
         .config("spark.sql.defaultCatalog", c)
         .config(f"spark.sql.catalog.{c}", "org.apache.iceberg.spark.SparkCatalog")
         .config(f"spark.sql.catalog.{c}.catalog-impl", "org.apache.iceberg.rest.RESTCatalog")
         .config(f"spark.sql.catalog.{c}.uri", cat.uri)
         .config(f"spark.sql.catalog.{c}.warehouse", cat.warehouse)
         .config(f"spark.sql.catalog.{c}.io-impl", "org.apache.iceberg.io.ResolvingFileIO")
         .config(f"spark.sql.catalog.{c}.s3.endpoint", storage.endpoint)
         .config(f"spark.sql.catalog.{c}.s3.path-style-access",
                 str(storage.path_style_access).lower())
         .config(f"spark.sql.catalog.{c}.s3.access-key-id", storage.access_key)
         .config(f"spark.sql.catalog.{c}.s3.secret-access-key", storage.secret_key)
         .config(f"spark.sql.catalog.{c}.oauth2-server-uri", cat.oauth2_server_uri)
         .config(f"spark.sql.catalog.{c}.credential", cat.credential)
         .config(f"spark.sql.catalog.{c}.scope", cat.scope)
         .config("spark.sql.extensions",
                 "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions"))
    return b.getOrCreate()


def replace_run(spark, table, df, run_id, policies):
    """Put `df`, the rows of one run, in the place of those the table holds for the same run_id
    and policies, in one commit. A run that is published for the first time has none there.

    A column that the table lacks is added to it, null in the rows it has. One that only the
    table has, because the file is from an older evaluator, is null in the new rows."""
    from pyspark.sql import functions as F

    key, value = WHOLE_RUN_ID
    if (key, value) not in {(r["key"], r["value"]) for r in spark.sql(f"SHOW TBLPROPERTIES {table}").collect()}:
        spark.sql(f"ALTER TABLE {table} SET TBLPROPERTIES ('{key}' = '{value}')")
    held = spark.table(table)
    again = held.where((F.col("run_id") == run_id) & F.col("policy").isin(policies)).count()
    if again:
        print(f"[publish] {table} has {again} rows of this run_id and policy: they are replaced")
    added = ", ".join(f"`{f.name}` {f.dataType.simpleString()}"
                      for f in df.schema if f.name not in held.columns)
    if added:
        spark.sql(f"ALTER TABLE {table} ADD COLUMNS ({added})")

    # Next to the rows to insert, the source has one row per policy that marks what to delete.
    clearing = df.select("policy").distinct().withColumn("clearing", F.lit(True))
    (df.withColumn("clearing", F.lit(False)).unionByName(clearing, allowMissingColumns=True)
       .createOrReplaceTempView("published_run"))
    columns = ", ".join(f"`{c}`" for c in df.columns)
    names = {f"policy_{i}": policy for i, policy in enumerate(policies)}
    # Run and policies are given as values, so that only files that can hold such rows are read
    # and a job that publishes another run or policy at the same time is not in the way.
    spark.sql(f"""
        MERGE INTO {table} t USING published_run s
        ON s.clearing AND t.policy = s.policy
           AND t.run_id = :run_id AND t.policy IN ({", ".join(f":{n}" for n in names)})
        WHEN MATCHED THEN DELETE
        WHEN NOT MATCHED AND NOT s.clearing THEN INSERT ({columns}) VALUES ({columns})
    """, args={"run_id": run_id, **names})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("results", help="parquet written by run_eval.py")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--namespace", default=NAMESPACE)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    import pyarrow.parquet as pq
    rows = pq.read_table(a.results).to_pylist()
    run_id = a.run_id or f"{rows[0]['policy']}-{int(time.time())}-{os.urandom(3).hex()}"
    published = {"evaluated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "code_sha": _git_sha()}
    if any(k not in rows[0] for k in published):
        print("[publish] the results do not say when and with which code they were made: "
              "date and commit are those of now")
    for i, r in enumerate(rows):
        # Pairing evidence stays in the run parquet; keep the Iceberg schema stable.
        r.pop("decision_ids", None)
        rows[i] = {**published, **r, "run_id": run_id}
    # A column in which no row has a value, the weights of a policy without any for example, has no
    # type for Spark. Left out, it is null in the table as well.
    empty = [k for k in rows[0] if all(r[k] is None for r in rows)]
    rows = [{k: v for k, v in r.items() if k not in empty} for r in rows]
    print(f"[publish] {len(rows)} rows  run_id={run_id}  policy={rows[0]['policy']}")
    if a.dry_run:
        print("[publish] dry run — not writing"); return

    spark = build_spark()
    fq = f"iceberg.{a.namespace}.{TABLE}"
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS iceberg.{a.namespace}")
    df = spark.createDataFrame(rows)
    for last_try in (False, True):
        try:
            if spark.catalog.tableExists(fq):
                replace_run(spark, fq, df, run_id, sorted({r["policy"] for r in rows}))
            else:
                (df.writeTo(fq).tableProperty("format-version", "2").tableProperty(*WHOLE_RUN_ID)
                   .partitionedBy(df.policy).create())
            break
        except Exception as error:
            # Another job that publishes right now may just have created the table or added a
            # column to it. No row can end up there twice: a run replaces its own rows. Any other
            # error ends the program, also because PySpark can turn Ctrl-C into one.
            reason = " ".join(str(error).split("\n\tat ")[0].split())        # without the Java stack
            if last_try or not any(sign in reason for sign in OVERTAKEN):
                raise
            print(f"[publish] another job was quicker, trying once more: {reason}")
            if spark.catalog.tableExists(fq):
                spark.catalog.refreshTable(fq)
    print(f"[publish] wrote {fq}")
    spark.stop()


if __name__ == "__main__":
    main()
