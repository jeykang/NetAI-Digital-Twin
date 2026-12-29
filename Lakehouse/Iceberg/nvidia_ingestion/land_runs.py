"""Land the runs of evaluation/run_suite.py and the verdicts of evaluation/gate.py and
evaluation/compare_suites.py in Iceberg.

Input: the folders that these write on the host under user_data/runs/ (the spark-iceberg
container sees them at /user_data/runs). A folder has all that is landed of it, so neither the
dataset nor the evaluation code has to be there.

    eval.run          a row per complete run: what ran on what, with which versions, how it ended
    eval.decision     a row per open-loop case and seed, with the plan
    eval.rollout      a row per closed-loop case and seed, with the path driven, beside the
                      rollouts that build_rollout_table.py lands (evaluation/EPISODES.md)
    eval.suite, eval.suite_case, eval.policy
                      the suites and the policy sheets that these runs were made with
    eval.run_class    a row per run and class of clips (evaluation/classes.py), with the intervals
    eval.gate         a row per version of the candidate that a gate has judged. A gate that is
                      registered and not decided yet has one row, without a verdict. `latest`
                      marks the last start of a gate
    eval.gate_class   a row per verdict and class of clips: the same comparison for each of them
    eval.gate_scene   a row per verdict and case that was compared: what was known about the clip,
                      for whom it failed, and how it ended for each of the two
    eval.comparison   a row per version of a policy with which two suites have been compared, as in
                      eval.gate. Its cases are those of the two runs in eval.rollout or eval.decision
    eval.comparison_class
                      a row per such verdict and class of clips in the suite, compared with the whole control

Landing replaces the rows of what it lands, in one commit per table, and no others. The row in
eval.run comes last, so a run that is there has all of its cases, and the same command completes
a landing that was stopped. So does the row of a verdict. What is there is not landed again,
unless it has changed since or `--again` is given: do that after nvidia_gold.episode was built
anew, which can change the recording condition of a clip if its suite does not name one. A run
that is not complete is named and left out.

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
from nvidia_ingestion.table_updates import fit_table, frame, land

RUN = {"run_id": "string", "suite": "string", "suite_sha256": "string", "dataset": "string", "level": "string",
       "policy": "string", "fingerprint": "string", "weights_sha256": "string", "adapted": "array<string>",
       "seeds": "bigint", "horizon_s": "double", "step_s": "double", "registration": "string",
       "evaluator_version": "bigint", "code_sha": "string", "code_sha256": "string", "policy_code_sha256": "string",
       "simulator_version": "string", "renderer_version": "string", "machine": "string", "cases": "bigint",
       "scored": "bigint", "withdrawn": "bigint", "policy_faults": "bigint", "failed": "double", "score": "double",
       "plan_s": "double", "started_at": "string", "finished_at": "string", "record": "string"}
SUITE = {"suite": "string", "suite_sha256": "string", "title": "string", "dataset": "string", "purpose": "string", "level": "string",
         "release": "string", "release_sha256": "string", "chosen": "string", "horizon_s": "double", "takeover_s": "double",
         "drive_s": "double", "lead_s": "double", "history_s": "double", "clips": "bigint", "cases": "bigint",
         "left_out": "string", "note": "string"}
ABOUT_CLIP = {"situation": "string", "condition": "string", "traffic": "double", "perception": "double"}
SUITE_CASE = {"suite": "string", "suite_sha256": "string", "episode_id": "string", "clip_id": "string", "drive_id": "string",
              **ABOUT_CLIP, "t0_us": "bigint", "takeover_us": "bigint", "peak_us": "bigint", "clip_sha256": "string"}
CLASS = {"aspect": "string", "class": "string", "position": "bigint", "drives": "bigint", "cases": "bigint"}
RUN_CLASS = {"run_id": "string", "suite": "string", "suite_sha256": "string", "policy": "string", **CLASS, "failed": "double",
             "failed_low": "double", "failed_high": "double", "score": "double", "score_low": "double", "score_high": "double",
             "few": "boolean"}
POLICY = {"policy": "string", "fingerprint": "string", "title": "string", "sheet": "string"}
GATE = {"gate": "string", "terms_sha256": "string", "registered_at": "string", "suite": "string", "suite_sha256": "string",
        "baseline": "string", "candidate": "string", "measure": "string", "margin": "double", "seeds": "bigint",
        "verdict": "string", "why": "string", "worse_by": "double", "low": "double", "high": "double", "drives": "bigint",
        "cases": "bigint", "baseline_value": "double", "candidate_value": "double", "baseline_run": "string",
        "candidate_run": "string", "finished_at": "string", "latest": "boolean", "terms": "string", "record": "string"}
# Which verdict a row belongs to. A gate can judge the same run twice, but not at the same time
OF_GATE = {k: GATE[k] for k in ("gate", "finished_at", "latest", "candidate", "baseline", "candidate_run", "baseline_run", "measure", "margin")}
GATE_CLASS = {**OF_GATE, **CLASS, "says": "string", "candidate_value": "double", "baseline_value": "double", "worse_by": "double",
              "low": "double", "high": "double"}
ENDED = {"failed": "double", "score": "double", "outcome": "string", "after_s": "double", "partner": "string", "seed": "bigint"}
GATE_SCENE = {**OF_GATE, "episode_id": "string", "clip_id": "string", "drive_id": "string", "takeover_us": "bigint", "fails": "string",
              "worse_by": "double", **ABOUT_CLIP, "traffic_class": "string", "perception_class": "string",
              **{f"{who}_{name}": kind for who in ("candidate", "baseline") for name, kind in ENDED.items()}}
HARDER = {"suite_value": "double", "control_value": "double", "harder_by": "double", "low": "double", "high": "double"}
COMPARISON = {"comparison": "string", "terms_sha256": "string", "registered_at": "string", "policy": "string", "suite": "string",
              "suite_sha256": "string", "control": "string", "control_sha256": "string", "measure": "string", "margin": "double",
              "seeds": "bigint", "verdict": "string", "why": "string", **HARDER, "drives": "bigint", "control_drives": "bigint",
              "cases": "bigint", "control_cases": "bigint", "suite_run": "string", "control_run": "string", "finished_at": "string",
              "latest": "boolean", "terms": "string", "record": "string"}
OF_COMPARISON = {k: COMPARISON[k] for k in ("comparison", "finished_at", "latest", "policy", "suite", "control", "suite_run", "control_run",
                                            "measure", "margin")}
COMPARISON_CLASS = {**OF_COMPARISON, **CLASS, "says": "string", **HARDER}
# Those whose columns do not depend on a file
TABLES = {"run": RUN, "run_class": RUN_CLASS, "suite": SUITE, "suite_case": SUITE_CASE, "policy": POLICY, "gate": GATE,
          "gate_class": GATE_CLASS, "gate_scene": GATE_SCENE, "comparison": COMPARISON, "comparison_class": COMPARISON_CLASS}


def _read(*path):
    with open(os.path.join(*path), encoding="utf-8") as fh:
        return json.load(fh)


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
            [{**case, **which, **{k: clips[case["clip_id"]].get(k) for k in ABOUT_CLIP}, "drive_id": clips[case["clip_id"]]["drive"],
              "clip_sha256": clips[case["clip_id"]]["content"]} for case in suite["cases"]])


def class_rows(run):
    """Rows of eval.run_class. An older run has none until run_suite.py has read it again."""
    return [{**{k: run[k] for k in ("run_id", "suite", "suite_sha256", "policy")}, **part} for part in run.get("classes", [])]


def _compared(part, by, sides):
    """What a comparison found, with the names of the columns."""
    low, high = part.get("interval") or (None, None)
    return {**{k: part.get(k) for k in ("drives", "cases", by)}, "low": low, "high": high, **{f"{side}_value": part.get(side) for side in sides}}


def _judged(folder, kind):
    """(what was registered, its terms, every verdict on it) of a gate or a comparison. The last verdict comes last, and is empty
    if there is none yet."""
    registered, path = _read(folder, "registered.json"), os.path.join(folder, "verdict.json")
    last = _read(path) if os.path.exists(path) else {}
    return registered, registered[kind], [*last.get("earlier", []), last]


def _registered(registered, terms, judged):
    """The columns that every verdict has."""
    return {"terms_sha256": registered["sha256"], "registered_at": registered["at"], "terms": json.dumps(terms),
            **{k: judged.get(k) for k in ("verdict", "why")},
            "record": json.dumps({k: v for k, v in judged.items() if k not in ("earlier", "classes", "scenes")}) if judged else None}


def gate_rows(folder):
    """(rows of eval.gate, of eval.gate_class, of eval.gate_scene) of a gate. A verdict that is
    older than the classes has neither classes nor scenes."""
    registered, terms, verdicts = _judged(folder, "gate")
    how, rows, parts, scenes = ("worse_by", ("candidate", "baseline")), [], [], []
    for judged in verdicts:
        result = judged.get("result") or {}
        measure = result.get("measure") or terms["measure"]
        which = {"gate": terms["name"], "finished_at": judged.get("finished_at"), "latest": judged is verdicts[-1],
                 "candidate": terms["candidate"], "baseline": terms["baseline"], "candidate_run": judged.get("tried"),
                 "baseline_run": judged.get("runs", {}).get("baseline"), "measure": measure, "margin": terms["margin"].get(measure)}
        rows.append({**{k: terms[k] for k in ("suite", "suite_sha256", "seeds")}, **_compared(result, *how), **which,
                     **_registered(registered, terms, judged)})
        parts += [{**part, **_compared(part, *how), **which} for part in judged.get("classes", [])]
        scenes += [{**scene, **which, **{f"{axis}_class": scene["classes"][axis] for axis in ("traffic", "perception")},
                    **{f"{who}_{name}": scene[who][name] for who in ("candidate", "baseline") for name in ENDED}}
                   for scene in judged.get("scenes", [])]
    return rows, parts, scenes


def comparison_rows(folder):
    """(rows of eval.comparison, of eval.comparison_class) of a comparison of two suites."""
    registered, terms, verdicts = _judged(folder, "comparison")
    how, rows, parts = ("harder_by", ("suite", "control")), [], []
    for judged in verdicts:
        result = judged.get("result") or {}
        which = {"comparison": terms["name"], "finished_at": judged.get("finished_at"), "latest": judged is verdicts[-1],
                 **{k: judged.get(k) or terms[k] for k in ("suite", "control")},         # in the terms, a suite may be a file
                 **{k: terms[k] for k in ("policy", "measure", "margin")}, "suite_run": judged.get("tried"),
                 "control_run": judged.get("runs", {}).get("control")}
        rows.append({**{k: terms[k] for k in ("suite_sha256", "control_sha256", "seeds")}, **_compared(result, *how),
                     **{k: result.get(k) for k in ("control_drives", "control_cases")}, **which, **_registered(registered, terms, judged)})
        parts += [{**part, **_compared(part, *how), **which} for part in judged.get("classes", [])]
    return rows, parts


# kind of verdict -> (its folder, what makes its rows, the run that it is about, the tables of these rows after its own)
VERDICTS = {"gate": ("gates", gate_rows, "candidate_run", ("gate_class", "gate_scene")),
            "comparison": ("comparisons", comparison_rows, "suite_run", ("comparison_class",))}


def as_rollouts(cases, of_suites, conditions=None):
    """The cases of closed-loop runs with the columns of eval.rollout. The recording condition of a
    clip is the one that its suite names, as in the classes of the run: `of_suites` has run_id,
    clip_id, condition. Where it names none, it is the one in `conditions` (clip_conditions), if
    somebody has worked it out.

    `run` is the run_id, `rollout` says which repetition it is, and `seed` is the one that the
    policy was given, as for the other rollouts of AlpaSim. The parts of the score get names of
    their own, because HUGSIM has a `ttc`, too, and measures it in another way."""
    mode = F.element_at(F.split("episode_id", ":"), -2)             # tracks, or standin for drawn images
    out = (cases.join(of_suites, ["run_id", "clip_id"], "left").withColumn("rollout_key", F.concat_ws(":", F.lit("alpasim"), "run_id", "episode_id", "seed"))
                .withColumn("simulator", F.lit("alpasim"))
                .withColumn("serving_mode", F.concat(F.lit("closedloop-"), mode))
                .withColumn("rollout", F.col("seed").cast("string")).drop("seed", "level")
                .withColumnRenamed("policy_seed", "seed").withColumnRenamed("run_id", "run"))
    for part in ("ttc", "ep", "hc", "ec"):
        out = out.withColumnRenamed(part, f"score_{part}")
    if conditions is None:
        return out
    return (out.join(conditions.withColumnRenamed("condition", "of_episodes"), "clip_id", "left")
               .withColumn("condition", F.coalesce("condition", "of_episodes")).drop("of_episodes"))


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
    def stored(table, *columns):
        """What is there. Nothing, if it is to be landed again, or was landed before one of the columns was added."""
        name = f"{namespace}.{table}"
        if again or not spark.catalog.tableExists(name) or not set(columns) <= set(spark.table(name).columns):
            return []
        return [tuple(row) for row in spark.table(name).select(*columns).distinct().collect()]

    complete, unfinished = found(runs)
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {namespace}")
    there, classed = dict(stored("run", "run_id", "finished_at")), {run_id for run_id, in stored("run_class", "run_id")}
    new = [run for run in complete if there.get(run["run_id"]) != run["finished_at"] or run.get("classes") and run["run_id"] not in classed]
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
            of_suites = frame(spark, [{"run_id": run["run_id"], "clip_id": clip_id, "condition": about.get("condition")} for run in driven
                                      for clip_id, about in suites[run["suite_sha256"]]["clips"].items()],
                              {"run_id": "string", "clip_id": "string", "condition": "string"})
            land(spark, f"{namespace}.rollout", as_rollouts(cases(driven), of_suites, clip_conditions(spark, episodes)), ("simulator", "run"))
        which = frame(spark, new, {"run_id": "string"})
        land(spark, f"{namespace}.run_class", frame(spark, [row for run in new for row in class_rows(run)], RUN_CLASS), "run_id", which)
        land(spark, f"{namespace}.run", frame(spark, [run_row(run) for run in new], RUN), "run_id")
        for run in new:
            print(f"[runs] {run['run_id']}: {run['cases']} cases")

    for kind, (place, rows_of, about, others) in VERDICTS.items():
        verdicts = [rows_of(os.path.dirname(path)) for path in sorted(glob.glob(os.path.join(runs, place, "*", "registered.json")))]
        judged = {}
        for name, *verdict, _ in stored(kind, kind, "terms_sha256", about, "finished_at", "latest"):
            judged.setdefault(name, set()).add(tuple(verdict))
        verdicts = [rows for rows in verdicts if judged.get(rows[0][0][kind]) != {(r["terms_sha256"], r[about], r["finished_at"]) for r in rows[0]}]
        if verdicts:
            which = frame(spark, [rows[0][0] for rows in verdicts], {kind: "string"})
            for table, part in (*((table, k) for k, table in enumerate(others, 1)), (kind, 0)):         # the verdict comes last
                land(spark, f"{namespace}.{table}", frame(spark, [row for rows in verdicts for row in rows[part]], TABLES[table]), kind, which)
            print(f"[runs] {place}: " + ", ".join(f"{row[kind]} ({row['verdict'] or 'open'})" for rows in verdicts for row in rows[0]))
    for table, columns in TABLES.items():       # the empty ones as well, so that every query finds its tables and columns
        fit_table(spark, f"{namespace}.{table}", frame(spark, [], columns))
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
