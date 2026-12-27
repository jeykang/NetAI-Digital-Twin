"""Land the runs of evaluation/run_suite.py and the verdicts of evaluation/gate.py in Iceberg.

Input: the folders that the two write on the host under user_data/runs/ (the spark-iceberg
container sees them at /user_data/runs). A folder has all that is landed of it, so neither the
dataset nor the evaluation code has to be there.

    eval.run          a row per complete run: what ran on what, with which versions, how it ended
    eval.decision     a row per open-loop case and seed, with the plan
    eval.rollout      a row per closed-loop case and seed, with the path driven, beside the
                      rollouts that build_rollout_table.py lands (evaluation/EPISODES.md)
    eval.suite, eval.suite_case, eval.policy
                      the suites and the policy sheets that these runs were made with
    eval.gate         a row per version of the candidate that a gate has judged. A gate that is
                      registered and not decided yet has one row, without a verdict

Landing replaces the rows of what it lands, in one commit per table, and no others. The row in
eval.run comes last, so a run that is there has all of its cases, and the same command completes
a landing that was stopped. A run that is there is not landed again, unless it has been repeated
since or `--again` is given: do that after nvidia_gold.episode was built anew, which can change
the recording condition of a clip. A run that is not complete is named and left out.

Two jobs that land at the same time can get in each other's way. The later one then stops with
an error; start it again.

    spark-submit nvidia_ingestion/land_runs.py [--runs /user_data/runs] [--again]
"""
import argparse
import glob
import json
import os

from pyspark.sql import functions as F

from nvidia_ingestion.catalog_errors import is_absent
from nvidia_ingestion.config import NvidiaPipelineConfig, build_spark_session
from nvidia_ingestion.table_updates import land

RUN = {"run_id": "string", "suite": "string", "suite_sha256": "string", "dataset": "string", "level": "string",
       "policy": "string", "fingerprint": "string", "weights_sha256": "string", "adapted": "array<string>",
       "seeds": "bigint", "horizon_s": "double", "step_s": "double", "registration": "string",
       "evaluator_version": "bigint", "code_sha": "string", "code_sha256": "string", "policy_code_sha256": "string",
       "simulator_version": "string", "renderer_version": "string", "machine": "string", "cases": "bigint",
       "scored": "bigint", "withdrawn": "bigint", "policy_faults": "bigint", "failed": "double", "score": "double",
       "plan_s": "double", "started_at": "string", "finished_at": "string", "record": "string"}
SUITE = {"suite": "string", "suite_sha256": "string", "title": "string", "dataset": "string", "level": "string",
         "horizon_s": "double", "takeover_s": "double", "drive_s": "double", "history_s": "double", "clips": "bigint",
         "cases": "bigint", "left_out": "string", "note": "string"}
SUITE_CASE = {"suite": "string", "suite_sha256": "string", "episode_id": "string", "clip_id": "string", "drive_id": "string",
              "situation": "string", "t0_us": "bigint", "takeover_us": "bigint", "clip_sha256": "string"}
POLICY = {"policy": "string", "fingerprint": "string", "title": "string", "sheet": "string"}
GATE = {"gate": "string", "terms_sha256": "string", "registered_at": "string", "suite": "string", "suite_sha256": "string",
        "baseline": "string", "candidate": "string", "measure": "string", "margin": "double", "seeds": "bigint",
        "verdict": "string", "why": "string", "worse_by": "double", "low": "double", "high": "double", "drives": "bigint",
        "cases": "bigint", "baseline_value": "double", "candidate_value": "double", "baseline_run": "string",
        "candidate_run": "string", "finished_at": "string", "terms": "string", "record": "string"}


def _read(*path):
    with open(os.path.join(*path), encoding="utf-8") as fh:
        return json.load(fh)


def frame(spark, rows, columns):
    """A DataFrame with these columns, {name: type}, from dicts. What a dict lacks is null."""
    exact = {"double": float, "bigint": int}
    return spark.createDataFrame(
        [tuple(None if row.get(name) is None else exact.get(kind, lambda value: value)(row[name])
               for name, kind in columns.items()) for row in rows],
        ", ".join(f"`{name}` {kind}" for name, kind in columns.items()))


def found(runs):
    """(run.json of every complete run with its `folder`, names of the runs that are not complete)."""
    complete, open_ = [], []
    for path in sorted(glob.glob(os.path.join(runs, "*", "run.json"))):
        run = _read(path)
        if run["complete"]:
            complete.append({**run, "folder": os.path.dirname(path)})
        else:
            open_.append(run["run_id"])
    return complete, open_


# ── rows ─────────────────────────────────────────────────────────────────────────────────

def run_row(run):
    record = {k: v for k, v in run.items() if k != "folder"}
    return {**run, "weights_sha256": run["weights"].get("sha256"), "policy_faults": sum(run["policy_faults"].values()),
            "failed": run["summary"]["failed"], "score": run["summary"]["score"], "started_at": run["started"][0]["at"],
            "record": json.dumps(record)}


def suite_rows(suite):
    """(row of eval.suite, rows of eval.suite_case)"""
    which = {"suite": suite["name"], "suite_sha256": suite["sha256"]}
    clips = suite["clips"]
    return ({**suite, **which, "clips": len(clips), "cases": len(suite["cases"]), "left_out": json.dumps(suite["left_out"])},
            [{**case, **which, "drive_id": clips[case["clip_id"]]["drive"], "situation": clips[case["clip_id"]]["situation"],
              "clip_sha256": clips[case["clip_id"]]["content"]} for case in suite["cases"]])


def gate_rows(folder):
    registered = _read(folder, "registered.json")
    terms, path = registered["gate"], os.path.join(folder, "verdict.json")
    last = _read(path) if os.path.exists(path) else {}
    rows = []
    for judged in [*last.get("earlier", []), last]:
        result = judged.get("result") or {}
        measure = result.get("measure") or terms["measure"]
        low, high = result.get("interval") or (None, None)
        rows.append({
            **{k: terms[k] for k in ("suite", "suite_sha256", "baseline", "candidate", "seeds")},
            **{k: judged.get(k) for k in ("verdict", "why", "finished_at")},
            **{k: result.get(k) for k in ("worse_by", "drives", "cases")},
            "gate": terms["name"], "terms_sha256": registered["sha256"], "registered_at": registered["at"],
            "measure": measure, "margin": terms["margin"].get(measure), "low": low, "high": high,
            "baseline_value": result.get("baseline"), "candidate_value": result.get("candidate"),
            "baseline_run": judged.get("runs", {}).get("baseline"), "candidate_run": judged.get("tried"),
            "terms": json.dumps(terms),
            "record": json.dumps({k: v for k, v in judged.items() if k != "earlier"}) if judged else None})
    return rows


def as_rollouts(cases, conditions=None):
    """The cases of closed-loop runs with the columns of eval.rollout. `conditions` has the
    recording condition of the clips, if somebody has worked it out.

    `run` is the run_id, `rollout` says which repetition it is, and `seed` is the one that the
    policy was given, as for the other rollouts of AlpaSim. The parts of the score get names of
    their own, because HUGSIM has a `ttc`, too, and measures it in another way."""
    mode = F.element_at(F.split("episode_id", ":"), -2)             # tracks, or standin for drawn images
    out = (cases.withColumn("rollout_key", F.concat_ws(":", F.lit("alpasim"), "run_id", "episode_id", "seed"))
                .withColumn("simulator", F.lit("alpasim"))
                .withColumn("serving_mode", F.concat(F.lit("closedloop-"), mode))
                .withColumn("rollout", F.col("seed").cast("string")).drop("seed", "level")
                .withColumnRenamed("policy_seed", "seed").withColumnRenamed("run_id", "run"))
    for part in ("ttc", "ep", "hc", "ec"):
        out = out.withColumnRenamed(part, f"score_{part}")
    if conditions is None:
        return out.withColumn("condition", F.lit(None).cast("string"))
    return out.join(conditions, "clip_id", "left")


def clip_conditions(spark, episodes):
    """clip_id, condition from nvidia_gold.episode, where all rows of a clip have the same one.
    None without that table, which only exists for NVIDIA's dataset."""
    try:
        return spark.table(episodes).groupBy("clip_id").agg(F.min("condition").alias("condition"))
    except Exception as error:
        if is_absent(error, episodes):
            return None
        raise


# ── landing ──────────────────────────────────────────────────────────────────────────────

def land_runs(spark, namespace, runs, *, episodes, again=False):
    """Land what is new under the folder `runs` in the tables of `namespace` (catalog.name).
    Returns the ids of the runs that were landed."""
    complete, unfinished = found(runs)
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {namespace}")
    there = {}
    if not again and spark.catalog.tableExists(f"{namespace}.run"):
        there = {r.run_id: r.finished_at for r in spark.table(f"{namespace}.run").select("run_id", "finished_at").collect()}
    new = [run for run in complete if there.get(run["run_id"]) != run["finished_at"]]
    print(f"[runs] {len(new)} runs to land, {len(complete) - len(new)} are there already"
          + (f"; not complete, and left out: {', '.join(unfinished)}" if unfinished else ""))
    if new:
        suites = {run["suite_sha256"]: _read(run["folder"], "suite.json") for run in new}
        rows = [suite_rows(suite) for suite in suites.values()]
        land(spark, f"{namespace}.suite", frame(spark, [suite for suite, _ in rows], SUITE), "suite_sha256")
        land(spark, f"{namespace}.suite_case", frame(spark, [case for _, cases in rows for case in cases], SUITE_CASE), "suite_sha256")
        sheets = {run["fingerprint"]: {"policy": run["policy"], "fingerprint": run["fingerprint"], "title": run["policy_title"],
                                       "sheet": json.dumps(run["sheet"])} for run in new}
        land(spark, f"{namespace}.policy", frame(spark, list(sheets.values()), POLICY), "fingerprint")

        def cases(of):
            files = ["file://" + os.path.abspath(os.path.join(run["folder"], "cases.parquet")) for run in of]
            return spark.read.option("mergeSchema", "true").parquet(*files)

        decided = [run for run in new if run["level"] == "open_loop"]
        driven = [run for run in new if run["level"] != "open_loop"]
        if decided:
            land(spark, f"{namespace}.decision", cases(decided).drop("level"), "run_id")
        if driven:
            land(spark, f"{namespace}.rollout", as_rollouts(cases(driven), clip_conditions(spark, episodes)), ("simulator", "run"))
        land(spark, f"{namespace}.run", frame(spark, [run_row(run) for run in new], RUN), "run_id")
        for run in new:
            print(f"[runs] {run['run_id']}: {run['cases']} cases")

    gates = [row for path in sorted(glob.glob(os.path.join(runs, "gates", "*", "registered.json")))
             for row in gate_rows(os.path.dirname(path))]
    if gates:
        land(spark, f"{namespace}.gate", frame(spark, gates, GATE), "gate")
        print(f"[runs] gates: {', '.join(f'{g} ({v})' for g, v in ((r['gate'], r['verdict'] or 'open') for r in gates))}")
    return [run["run_id"] for run in new]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default="/user_data/runs", help="the folder of all runs (%(default)s)")
    ap.add_argument("--again", action="store_true", help="land the runs that are there already once more")
    ap.add_argument("--namespace", default="eval")
    a = ap.parse_args()
    cfg = NvidiaPipelineConfig()
    spark = build_spark_session(cfg, app_name="land-runs")
    land_runs(spark, f"{cfg.spark_catalog_name}.{a.namespace}", a.runs, again=a.again,
              episodes=f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}.episode")


if __name__ == "__main__":
    main()
