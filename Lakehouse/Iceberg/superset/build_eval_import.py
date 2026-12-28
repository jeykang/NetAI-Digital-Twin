#!/usr/bin/env python3
"""The dashboard over the `eval` tables: from a verdict to the classes of clips behind it, and from a class to its scenes. Another tab has
all policies, and another one the comparisons of two suites.

    python superset/build_eval_import.py [--write bundle.zip]

Needs `requests` and `pyyaml`, and that Superset and Trino are running (docker compose up -d superset trino). The tables come
from nvidia_ingestion/land_runs.py, which makes all of them the first time it runs, also if there is nothing to land yet.

What is there is brought up to date: every dataset and chart has the same id each time. They are imported one kind after the
other, because Superset only replaces what the import is about: an import of the dashboard would leave charts that are there
as they were, and say nothing. The connection called "Trino" is used if there is one and never changed.

The queries are written so that Trino and Spark both understand them. tests/audit/test_land_runs.py runs them on Spark and
compares what they return with the columns that are declared here.
"""
import argparse
import io
import json
import os
import sys
import uuid
import zipfile

SUPERSET_URL = "http://localhost:8088"
USERNAME = "admin"
PASSWORD = os.environ.get("SUPERSET_ADMIN_PASSWORD") or "admin"
CONNECTION = {"database_name": "Trino", "sqlalchemy_uri": "trino://admin@trino:8080/iceberg",
              "uuid": "ee777ec4-517c-4386-92af-21cc43684489", "expose_in_sqllab": True, "allow_run_async": False, "allow_ctas": False,
              "allow_cvas": False, "allow_dml": False, "extra": {"allows_virtual_table_explore": True}, "version": "1.0.0"}
SLUG = "proving-ground"


def fixed(name):
    """The same id for the same name each time."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"netai/eval-dashboard/{name}"))


# ── what is asked ────────────────────────────────────────────────────────────────────────

# As in evaluation/classes.py
ASPECTS = {"situation": "situation", "condition": "light", "traffic": "traffic", "perception": "perception"}
WHICH_CLASS = "CASE c.aspect WHEN 'all' THEN 'all' " + " ".join(
    f"WHEN '{aspect}' THEN concat('{name}: ', c.class)" for aspect, name in ASPECTS.items()) + " END"
PLACE = "c.position + CASE c.aspect WHEN 'all' THEN 0 " + " ".join(
    f"WHEN '{aspect}' THEN {100 * k}" for k, aspect in enumerate(ASPECTS, 1)) + " END"
# A gate that has judged several versions of its candidate has a verdict for each of them, and so has a comparison
WHICH_VERDICT = "CASE WHEN {0}.latest THEN {0}.{1} ELSE concat({0}.{1}, ' (', {0}.finished_at, ')') END"
MEASURE = "CASE {0}.measure WHEN 'failed' THEN 'share of failed cases' WHEN 'score' THEN 'mean score' ELSE 'not chosen yet' END"
WHICH_SUITE = "concat({0}, ' ', substr({1}.suite_sha256, 1, 8))"


def between(low, high):
    """An interval as text, in points."""
    low, high = (f"CAST(CAST(100 * {end} AS DECIMAL(5, 1)) AS VARCHAR(10))" for end in (low, high))
    return f"concat({low}, ' to ', {high})"


def column(kind, title, about=None):
    return {"type": kind, "verbose_name": title, "description": about}


TEXT, NUMBER, COUNT, YES_NO = "VARCHAR", "DOUBLE", "BIGINT", "BOOLEAN"
POINTS = "In points: hundredths of the share of failed cases, or of the score"
VERDICT = column(TEXT, "verdict of", "The gate. With a time in brackets, it is about an earlier version of the candidate")
OF_CLASS = {"class_name": column(TEXT, "class", "The kind of clip. Each clip is in one class of every aspect, and in 'all'"),
            "place": column(COUNT, "place", "The order of the classes")}
COMPARED = {
    "drives": column(COUNT, "drives", "Clips of one drive count once"), "cases": column(COUNT, "cases"),
    "candidate_value": column(NUMBER, "value of the candidate", POINTS), "baseline_value": column(NUMBER, "value of the baseline", POINTS),
    "worse_by": column(NUMBER, "worse by", "How much worse the candidate is, in points. Below zero it is better"),
    "worse_between": column(TEXT, "95% interval", "Where the true difference is likely to be, in points")}
OF_SUITES = column(TEXT, "comparison", "With a time in brackets, it was made with an earlier version of the policy")
SET_AGAINST = {
    "suite_value": column(NUMBER, "value on the suite", POINTS), "control_value": column(NUMBER, "value on the control", POINTS),
    "harder_by": column(NUMBER, "harder by", "How much harder it is than the control, in points. Below zero it is easier"),
    "harder_between": column(TEXT, "95% interval", "Where the true difference is likely to be, in points")}

DATASETS = {
    "verdicts": {
        "title": "Proving ground: verdicts",
        "about": "A row for every version of a candidate that a gate has judged",
        "sql": f"""
SELECT {WHICH_VERDICT.format('g', 'gate')} AS verdict_of, COALESCE(g.verdict, 'open') AS verdict, g.candidate, g.baseline,
       {WHICH_SUITE.format('COALESCE(s.suite, g.suite)', 'g')} AS suite, s.dataset, s.release, {MEASURE.format('g')} AS measure, 100 * g.margin AS margin,
       g.drives, g.cases, 100 * g.candidate_value AS candidate_value, 100 * g.baseline_value AS baseline_value,
       100 * g.worse_by AS worse_by, {between('g.low', 'g.high')} AS worse_between, g.why,
       g.registered_at, g.finished_at, g.candidate_run, g.baseline_run
FROM iceberg.eval.gate g LEFT JOIN iceberg.eval.suite s ON s.suite_sha256 = g.suite_sha256""",
        "columns": {
            "verdict_of": VERDICT,
            "verdict": column(TEXT, "verdict", "pass, fail, inconclusive (too few drives to tell), stopped, or open: not decided yet"),
            "candidate": column(TEXT, "candidate"), "baseline": column(TEXT, "baseline"), "suite": column(TEXT, "suite"),
            "dataset": column(TEXT, "dataset"), "release": column(TEXT, "Gold release"), "measure": column(TEXT, "measured by"),
            "margin": column(NUMBER, "allowed", "How much worse the candidate may be, in points"), **COMPARED,
            "why": column(TEXT, "why"), "registered_at": column(TEXT, "terms fixed at"), "finished_at": column(TEXT, "decided at"),
            "candidate_run": column(TEXT, "run of the candidate"), "baseline_run": column(TEXT, "run of the baseline")},
        "metrics": {"newest": "MAX(COALESCE(finished_at, registered_at))"}},
    "verdict_classes": {
        "title": "Proving ground: verdicts by class",
        "about": "The comparison behind a verdict for each class of clips. The classes are reported and decide nothing",
        "sql": f"""
SELECT {WHICH_VERDICT.format('c', 'gate')} AS verdict_of, c.candidate, c.baseline, {WHICH_CLASS} AS class_name, {PLACE} AS place, c.says,
       {MEASURE.format('c')} AS measure, c.drives, c.cases, 100 * c.candidate_value AS candidate_value, 100 * c.baseline_value AS baseline_value,
       100 * c.worse_by AS worse_by, {between('c.low', 'c.high')} AS worse_between
FROM iceberg.eval.gate_class c""",
        "columns": {
            "verdict_of": VERDICT, "candidate": column(TEXT, "candidate"), "baseline": column(TEXT, "baseline"), **OF_CLASS,
            "says": column(TEXT, "the candidate is", "worse, better, within the margin, or too few drives to tell"),
            "measure": column(TEXT, "measured by"), **COMPARED}},
    "verdict_scenes": {
        "title": "Proving ground: scenes behind verdicts",
        "about": "Every case that was compared, once for each class that its clip is in: ask for one class, or count each case once",
        "sql": f"""
WITH scene AS (
  SELECT {WHICH_VERDICT.format('s', 'gate')} AS verdict_of, s.candidate, s.baseline, s.episode_id, s.clip_id, s.drive_id,
         CASE s.fails WHEN 'candidate' THEN 'only the candidate' WHEN 'baseline' THEN 'only the baseline' ELSE s.fails END AS fails,
         100 * s.worse_by AS worse_by, COALESCE(s.situation, 'not known') AS situation, COALESCE(s.condition, 'not known') AS light,
         s.traffic, s.perception, s.traffic_class, s.perception_class, s.candidate_outcome, s.candidate_after_s,
         100 * s.candidate_score AS candidate_score, s.baseline_outcome, s.baseline_after_s, 100 * s.baseline_score AS baseline_score
  FROM iceberg.eval.gate_scene s)
SELECT 'all' AS class_name, scene.* FROM scene""" + "".join(
            f"\nUNION ALL SELECT concat('{name}: ', {value}), scene.* FROM scene" for name, value in (
                ("situation", "situation"), ("light", "light"), ("traffic", "traffic_class"), ("perception", "perception_class"))),
        "columns": {
            "class_name": OF_CLASS["class_name"], "verdict_of": VERDICT, "candidate": column(TEXT, "candidate"),
            "baseline": column(TEXT, "baseline"), "episode_id": column(TEXT, "case"), "clip_id": column(TEXT, "clip"),
            "drive_id": column(TEXT, "drive"), "fails": column(TEXT, "who fails"),
            "worse_by": column(NUMBER, "worse by", "How much worse the candidate is in this case, in points"),
            "situation": column(TEXT, "situation"), "light": column(TEXT, "light"),
            "traffic": column(NUMBER, "traffic", "How much there is, as a rank from 0 to 1 among all clips of the dataset"),
            "perception": column(NUMBER, "perception", "How hard it is to see, as a rank from 0 to 1 among all clips of the dataset"),
            "traffic_class": column(TEXT, "range of traffic"), "perception_class": column(TEXT, "range of perception"),
            "candidate_outcome": column(TEXT, "candidate"),
            "candidate_after_s": column(NUMBER, "after (s)", "Seconds from the takeover until it failed"),
            "candidate_score": column(NUMBER, "candidate's score", "0 to 100"), "baseline_outcome": column(TEXT, "baseline"),
            "baseline_after_s": column(NUMBER, "baseline after (s)", "Seconds from the takeover until it failed"),
            "baseline_score": column(NUMBER, "baseline's score", "0 to 100")}},
    "comparisons": {
        "title": "Proving ground: suites compared",
        "about": "Two suites for one policy: is one of them harder? A row for every version of the policy",
        "sql": f"""
SELECT {WHICH_VERDICT.format('p', 'comparison')} AS comparison_of, COALESCE(p.verdict, 'open') AS verdict, p.policy,
       {WHICH_SUITE.format('COALESCE(s.suite, p.suite)', 'p')} AS suite,
       concat(COALESCE(k.suite, p.control), ' ', substr(p.control_sha256, 1, 8)) AS control,
       s.dataset, s.level, s.release, {MEASURE.format('p')} AS measure, 100 * p.margin AS margin, p.drives, p.control_drives, p.cases, p.control_cases,
       100 * p.suite_value AS suite_value, 100 * p.control_value AS control_value, 100 * p.harder_by AS harder_by,
       {between('p.low', 'p.high')} AS harder_between, p.why, p.registered_at, p.finished_at, p.suite_run, p.control_run
FROM iceberg.eval.comparison p LEFT JOIN iceberg.eval.suite s ON s.suite_sha256 = p.suite_sha256
  LEFT JOIN iceberg.eval.suite k ON k.suite_sha256 = p.control_sha256""",
        "columns": {
            "comparison_of": OF_SUITES,
            "verdict": column(TEXT, "the suite is", "harder, not harder, inconclusive (too few drives to tell), stopped, or open: not decided yet"),
            "policy": column(TEXT, "policy"), "suite": column(TEXT, "suite"), "control": column(TEXT, "control"), "dataset": column(TEXT, "dataset"),
            "level": column(TEXT, "level"), "release": column(TEXT, "Gold release"), "measure": column(TEXT, "measured by"),
            "margin": column(NUMBER, "equally hard up to", "So many points harder still count as equally hard"),
            "drives": column(COUNT, "drives of the suite", "Clips of one drive count once"), "control_drives": column(COUNT, "drives of the control"),
            "cases": column(COUNT, "cases of the suite"), "control_cases": column(COUNT, "cases of the control"), **SET_AGAINST,
            "why": column(TEXT, "why"), "registered_at": column(TEXT, "terms fixed at"), "finished_at": column(TEXT, "decided at"),
            "suite_run": column(TEXT, "run on the suite"), "control_run": column(TEXT, "run on the control")},
        "metrics": {"newest": "MAX(COALESCE(finished_at, registered_at))"}},
    "comparison_classes": {
        "title": "Proving ground: suites compared by class",
        "about": "Each class of clips in the suite against the whole control. The classes are reported and decide nothing",
        "sql": f"""
SELECT {WHICH_VERDICT.format('c', 'comparison')} AS comparison_of, c.policy, c.suite, c.control, {WHICH_CLASS} AS class_name, {PLACE} AS place, c.says,
       {MEASURE.format('c')} AS measure, c.drives, c.cases, 100 * c.suite_value AS suite_value, 100 * c.control_value AS control_value,
       100 * c.harder_by AS harder_by, {between('c.low', 'c.high')} AS harder_between
FROM iceberg.eval.comparison_class c""",
        "columns": {
            "comparison_of": OF_SUITES, "policy": column(TEXT, "policy"), "suite": column(TEXT, "suite"), "control": column(TEXT, "control"), **OF_CLASS,
            "says": column(TEXT, "this class is", "harder or easier than the control, within the margin, or too few drives to tell"),
            "measure": column(TEXT, "measured by"), "drives": COMPARED["drives"], "cases": COMPARED["cases"],
            **SET_AGAINST, "suite_value": column(NUMBER, "value in this class", POINTS)}},
    "policy_classes": {
        "title": "Proving ground: policies by class",
        "about": "How the newest run of each policy on a suite did in each class of clips",
        "sql": f"""
WITH newest AS (
  SELECT r.run_id, r.suite, r.suite_sha256, r.policy, r.level, r.finished_at,
         row_number() OVER (PARTITION BY r.suite_sha256, r.policy ORDER BY r.finished_at DESC, r.run_id) AS nth
  FROM iceberg.eval.run r),
known AS (
  SELECT r.run_id, {WHICH_SUITE.format('r.suite', 'r')} AS suite, r.policy, r.level, r.finished_at, {WHICH_CLASS} AS class_name, {PLACE} AS place,
         c.drives, c.cases, c.few, c.failed, c.failed_low, c.failed_high, c.score, c.score_low, c.score_high,
         MAX(c.drives) OVER (PARTITION BY r.suite_sha256, c.aspect, c.class) AS most,
         MIN(CASE WHEN c.few THEN 1 ELSE 0 END) OVER (PARTITION BY r.suite_sha256, c.aspect, c.class) AS all_few
  FROM iceberg.eval.run_class c JOIN newest r ON r.run_id = c.run_id AND r.nth = 1)
SELECT suite, policy, level, finished_at, run_id, class_name, place,
       concat(class_name, ' (', CAST(most AS VARCHAR(10)), CASE WHEN most = 1 THEN ' drive' ELSE ' drives' END,
              CASE WHEN all_few = 1 THEN ', too few)' ELSE ')' END) AS class_and_drives,
       drives, cases, few, 100 * failed AS failed, {between('failed_low', 'failed_high')} AS failed_between,
       100 * score AS score, {between('score_low', 'score_high')} AS score_between
FROM known""",
        "columns": {
            "suite": column(TEXT, "suite", "Its name, and the beginning of the hash of what is in it"), "policy": column(TEXT, "policy"),
            "level": column(TEXT, "level"), "finished_at": column(TEXT, "finished at"), "run_id": column(TEXT, "run"), **OF_CLASS,
            "class_and_drives": column(TEXT, "class and its drives", "'too few': without a single failure in so many drives, a policy "
                                       "could still fail in more than 10% of its kind"),
            "drives": COMPARED["drives"], "cases": COMPARED["cases"], "few": column(YES_NO, "too few drives"),
            "failed": column(NUMBER, "failed (%)", "Share of failed cases, averaged over drives"),
            "failed_between": column(TEXT, "95% interval of failed"),
            "score": column(NUMBER, "score (0 to 100)", "Mean score, averaged over drives"),
            "score_between": column(TEXT, "95% interval of the score")},
        "metrics": {"newest": "MAX(finished_at)", "failed_cases": "AVG(failed)", "mean_score": "AVG(score)"}},
    "runs": {
        "title": "Proving ground: runs",
        "about": "Every complete run",
        "sql": f"""
SELECT {WHICH_SUITE.format('r.suite', 'r')} AS suite, r.policy, r.level, r.dataset, s.release, r.seeds, array_join(r.adapted, ', ') AS adapted, r.cases, r.scored,
       r.withdrawn, r.policy_faults, 100 * r.failed AS failed, 100 * r.score AS score, r.machine, r.started_at, r.finished_at, r.run_id
FROM iceberg.eval.run r LEFT JOIN iceberg.eval.suite s ON s.suite_sha256 = r.suite_sha256""",
        "columns": {
            "suite": column(TEXT, "suite"), "policy": column(TEXT, "policy"), "level": column(TEXT, "level"), "dataset": column(TEXT, "dataset"),
            "release": column(TEXT, "Gold release"), "seeds": column(COUNT, "seeds"),
            "adapted": column(TEXT, "adapted", "How the inputs differ from what the policy was made for"), "cases": column(COUNT, "cases"),
            "scored": column(COUNT, "scored"), "withdrawn": column(COUNT, "withdrawn", "Cases that nobody can judge"),
            "policy_faults": column(COUNT, "faults of the policy", "Cases that it ended itself. They count as failed"),
            "failed": column(NUMBER, "failed (%)", "Share of failed cases, averaged over drives"), "score": column(NUMBER, "score (0 to 100)"),
            "machine": column(TEXT, "machine"), "started_at": column(TEXT, "started at"), "finished_at": column(TEXT, "finished at"),
            "run_id": column(TEXT, "run")}},
}


# ── how it is shown ──────────────────────────────────────────────────────────────────────

GOOD, BAD, WAIT = "#ACE1C4", "#EFA1AA", "#FDE380"         # behind the word that says the same
HARDER, EASIER = "#BBD9F7", "#FAD0BA"                      # which is neither good nor bad
ONE_DIGIT = {"d3NumberFormat": ".1f"}
SIGNED = {"d3NumberFormat": "+.1f"}
RANK = {"d3NumberFormat": ".2f", "showCellBars": False}


def table(columns, by, look=None, colours=(), rows=1000, page=0, down=False, count=None):
    """A table with these columns of the dataset, sorted by the columns in `by`. With `count`, each combination of them is shown
    once, with the number of different values that this column has in it."""
    form = {"viz_type": "table", "row_limit": rows, "page_length": page, "include_search": True, "show_cell_bars": False,
            "table_timestamp_format": "smart_date", "allow_rearrange_columns": True, "column_config": look or {},
            "conditional_formatting": [{"column": name, "operator": "=", "targetValue": value, "colorScheme": colour}
                                       for name, value, colour in colours]}
    if count is None:
        return {**form, "query_mode": "raw", "all_columns": columns, "order_by_cols": [json.dumps([name, not down]) for name in by]}
    return {**form, "query_mode": "aggregate", "groupby": columns, "metrics": [metric("COUNT_DISTINCT", count, "cases")],
            "timeseries_limit_metric": metric("MAX", *by, "first"), "order_desc": down}


def metric(how, of, name):
    return {"expressionType": "SIMPLE", "column": {"column_name": of}, "aggregate": how, "label": name, "hasCustomLabel": True}


def heat(metric, colours):
    return {"viz_type": "heatmap_v2", "x_axis": "policy", "groupby": "class_and_drives", "metric": metric, "linear_color_scheme": colours,
            "normalize_across": "heatmap", "normalized": False, "sort_x_axis": "alpha_asc", "sort_y_axis": "alpha_desc", "show_legend": True,
            "show_percentage": False, "show_values": True, "y_axis_format": ".1f", "value_bounds": [0, 100], "row_limit": 1000,
            "xscale_interval": 1, "yscale_interval": 1, "x_axis_label_rotation": 45, "left_margin": 40, "bottom_margin": 30,       # room for every name
            "border_color": {"r": 255, "g": 255, "b": 255, "a": 1}, "border_width": 1}


VERDICTS = (("verdict", "pass", GOOD), ("verdict", "fail", BAD), ("verdict", "inconclusive", WAIT), ("verdict", "stopped", WAIT))
CHARTS = {
    "verdicts": ("Verdicts", "verdicts", table(
        ["verdict_of", "verdict", "candidate", "baseline", "measure", "candidate_value", "baseline_value", "worse_by", "worse_between", "margin",
         "drives", "why", "suite", "release", "finished_at", "registered_at", "candidate_run", "baseline_run"], by=["finished_at"], down=True,
        look={"candidate_value": ONE_DIGIT, "baseline_value": ONE_DIGIT, "worse_by": SIGNED, "margin": ONE_DIGIT, "verdict_of": {"columnWidth": 150},
              "worse_between": {"columnWidth": 100}, "why": {"columnWidth": 330}}, colours=VERDICTS)),
    "verdict_classes": ("The verdict by class", "verdict_classes", table(
        ["class_name", "says", "drives", "worse_by", "worse_between", "candidate_value", "baseline_value"], by=["place"],
        look={"candidate_value": ONE_DIGIT, "baseline_value": ONE_DIGIT, "worse_by": SIGNED, "class_name": {"columnWidth": 125},
              "says": {"columnWidth": 90}, "worse_between": {"columnWidth": 100}},
        colours=(("says", "better", GOOD), ("says", "worse", BAD)))),
    "verdict_scenes": ("The scenes behind it", "verdict_scenes", table(
        ["clip_id", "fails", "worse_by", "candidate_outcome", "candidate_after_s", "baseline_outcome", "situation", "light", "traffic", "perception"],
        by=["worse_by"], down=True, count="episode_id", page=20,
        look={"worse_by": SIGNED, "candidate_after_s": ONE_DIGIT, "traffic": RANK, "perception": RANK})),
    "comparisons": ("Is the suite harder than its control?", "comparisons", table(
        ["comparison_of", "verdict", "policy", "suite_value", "control_value", "harder_by", "harder_between", "margin", "drives", "control_drives", "why",
         "suite", "control", "measure", "level", "release", "finished_at", "registered_at", "suite_run", "control_run"], by=["finished_at"], down=True,
        look={"suite_value": ONE_DIGIT, "control_value": ONE_DIGIT, "harder_by": SIGNED, "margin": ONE_DIGIT, "comparison_of": {"columnWidth": 190},
              "harder_between": {"columnWidth": 100}, "why": {"columnWidth": 330}, "measure": {"columnWidth": 150},
              **{name: {"columnWidth": 190} for name in ("suite", "control")}, **{name: {"columnWidth": 310} for name in ("suite_run", "control_run")}},
        colours=(("verdict", "harder", HARDER), ("verdict", "inconclusive", WAIT), ("verdict", "stopped", WAIT)))),
    "comparison_classes": ("Each class of the suite against the whole control", "comparison_classes", table(
        ["class_name", "says", "drives", "harder_by", "harder_between", "suite_value", "control_value"], by=["place"],
        look={"suite_value": ONE_DIGIT, "control_value": ONE_DIGIT, "harder_by": SIGNED},
        colours=(("says", "harder", HARDER), ("says", "easier", EASIER)))),
    "failed_by_class": ("Failed cases by policy and class, in % (darker is worse)", "policy_classes", heat("failed_cases", "schemeOranges")),
    "score_by_class": ("Score by policy and class, 0 to 100 (darker is better)", "policy_classes", heat("mean_score", "schemeBlues")),
    "policy_classes": ("The same in numbers, with intervals", "policy_classes", table(
        ["class_name", "policy", "drives", "few", "failed", "failed_between", "score", "score_between", "run_id"], by=["place", "policy"], page=20,
        look={"failed": ONE_DIGIT, "score": ONE_DIGIT})),
    "runs": ("Runs", "runs", table(
        ["suite", "policy", "level", "failed", "score", "cases", "scored", "withdrawn", "policy_faults", "adapted", "seeds", "dataset", "release",
         "machine", "finished_at", "run_id"], by=["finished_at"], down=True, look={"failed": ONE_DIGIT, "score": ONE_DIGIT}, page=20)),
}

HOW_TO_READ = {
    "verdicts": """Choose a verdict in the filter. Below are the classes of clips that it covers and the scenes behind it, with those first in which
the candidate did worse. **Click a class to see only its scenes.** All values are in points: hundredths of the share of failed cases, or of the score.

Only the verdict decides. The classes hold fewer drives, and where these are too few to tell, the table says so. The page that the gate has written,
`user_data/runs/gates/<gate>/scorecard.html`, has the intervals as a picture and the scenes drawn from above.""",
    "policies": """How the newest run of each policy on the chosen suite did, in all clips and in each class of them. *Too few* drives: without a single
failure in so many, a policy could still fail in more than 10% of its kind.

If the images were converted for a policy (see *adapted*), its result says how well it drives with the cameras of this dataset, not how good it is
with its own.""",
    "suites": """One policy has driven two suites. Does it do worse on the first than on the second, its control? This is how to test whether Gold
holds harder situations than clips picked at random. All values are in points: hundredths of the share of failed cases, or of the score.

Choose a comparison in the filter to see which classes of its suite are harder than the whole control. The classes decide nothing. Another policy may
find the two suites equally hard, so each policy has a comparison of its own. The scenes are in `user_data/runs/comparisons/<comparison>/scorecard.html`.""",
}
# tab -> (its title, rows of (what, its width of 12, its height))
TABS = {"verdicts": ("Verdicts", [[("text", 12, 17)], [("verdicts", 12, 46)], [("verdict_classes", 5, 82), ("verdict_scenes", 7, 82)]]),
        "policies": ("Policies", [[("text", 12, 15)], [("failed_by_class", 6, 80), ("score_by_class", 6, 80)], [("policy_classes", 12, 70)],
                                  [("runs", 12, 60)]]),
        "suites": ("Suites", [[("text", 12, 17)], [("comparisons", 12, 46)], [("comparison_classes", 12, 70)]])}
# title -> (dataset, column, tab, charts of the tab that it leaves alone, sorted by, only one at a time)
FILTERS = {"Verdict": ("verdicts", "verdict_of", "verdicts", ("verdicts",), "newest", True),
           "Who fails": ("verdict_scenes", "fails", "verdicts", ("verdicts", "verdict_classes"), None, False),
           "Suite": ("policy_classes", "suite", "policies", ("runs",), "newest", True),
           "Comparison": ("comparisons", "comparison_of", "suites", ("comparisons",), "newest", True)}
CLICKS = {"verdict_classes": ("verdict_scenes",)}       # a click in the first is a filter for the others
NUMBER_OF = {name: k for k, name in enumerate(CHARTS, 1)}       # Superset puts its own in their place


def dashboard():
    layout = {"DASHBOARD_VERSION_KEY": "v2", "ROOT_ID": {"type": "ROOT", "id": "ROOT_ID", "children": ["TABS-eval"]},
              "GRID_ID": {"type": "GRID", "id": "GRID_ID", "children": [], "parents": ["ROOT_ID"]},
              "HEADER_ID": {"type": "HEADER", "id": "HEADER_ID", "meta": {"text": "Driving policies in the proving ground"}},
              "TABS-eval": {"type": "TABS", "id": "TABS-eval", "children": [], "parents": ["ROOT_ID"], "meta": {}}}

    def put(kind, key, parents, **meta):
        layout[key] = {"type": kind, "id": key, "children": [], "parents": parents, "meta": meta}
        layout[parents[-1]]["children"].append(key)
        return [*parents, key]

    for tab, (title, rows) in TABS.items():
        inside = put("TAB", f"TAB-{tab}", ["ROOT_ID", "TABS-eval"], text=title, defaultText="Tab title", placeholder="Tab title")
        for k, row in enumerate(rows):
            line = put("ROW", f"ROW-{tab}-{k}", inside, background="BACKGROUND_TRANSPARENT")
            for name, width, height in row:
                if name == "text":
                    put("MARKDOWN", f"MARKDOWN-{tab}", line, code=HOW_TO_READ[tab], width=width, height=height)
                else:
                    put("CHART", f"CHART-{name}", line, chartId=NUMBER_OF[name], uuid=fixed(f"chart/{name}"), sliceName=CHARTS[name][0],
                        width=width, height=height)
    # An import puts the numbers of the charts right where charts are excluded. "chartsInScope" it leaves alone, and the page works it out itself
    everywhere = {"rootPath": ["ROOT_ID"], "excluded": []}
    return {
        "dashboard_title": "Driving policies in the proving ground", "description": "From a verdict to the classes and the scenes behind it",
        "css": "", "slug": SLUG, "uuid": fixed("dashboard"), "position": layout, "version": "1.0.0", "published": True,
        "metadata": {
            "color_scheme": "", "label_colors": {}, "shared_label_colors": [], "map_label_colors": {}, "color_scheme_domain": [], "expanded_slices": {},
            "refresh_frequency": 0, "timed_refresh_immune_slices": [], "default_filters": "{}", "cross_filters_enabled": True,
            "global_chart_configuration": {"scope": everywhere, "chartsInScope": []},
            "chart_configuration": {str(k): {"id": k, "crossFilters": {
                "scope": {"rootPath": ["ROOT_ID"], "excluded": [other for them, other in NUMBER_OF.items() if them not in CLICKS.get(name, ())]},
                "chartsInScope": []}} for name, k in NUMBER_OF.items()},
            "native_filter_configuration": [{
                "id": f"NATIVE_FILTER-{name.lower().replace(' ', '-')}", "name": name, "type": "NATIVE_FILTER", "filterType": "filter_select",
                "description": "", "targets": [{"datasetUuid": fixed(f"dataset/{dataset}"), "column": {"name": of}}],
                "scope": {"rootPath": [f"TAB-{tab}"], "excluded": [NUMBER_OF[other] for other in leaves]}, "requiredFirst": single,
                "controlValues": {"multiSelect": not single, "enableEmptyFilter": single, "defaultToFirstItem": single, "sortAscending": newest is None,
                                  "searchAllOptions": False, "inverseSelection": False},
                **({"sortMetric": newest} if newest else {}), "cascadeParentIds": [],
                "defaultDataMask": {"extraFormData": {}, "filterState": {}, "ownState": {}}}
                for name, (dataset, of, tab, leaves, newest, single) in FILTERS.items()]}}


# ── what is sent ─────────────────────────────────────────────────────────────────────────

def files(connection=CONNECTION["uuid"]):
    """{kind: {name of the file: what is in it}}"""
    return {
        "database": {"databases/Trino.yaml": {**CONNECTION, "uuid": connection}},
        "dataset": {f"datasets/Trino/{name}.yaml": {
            "table_name": ds["title"], "description": ds["about"], "catalog": "iceberg", "schema": "eval", "sql": ds["sql"].strip(), "main_dttm_col": None,
            "default_endpoint": None, "offset": 0, "cache_timeout": None, "params": None, "template_params": None, "filter_select_enabled": True,
            "fetch_values_predicate": None, "extra": None, "uuid": fixed(f"dataset/{name}"), "database_uuid": connection, "version": "1.0.0",
            "columns": [{"column_name": key, "is_dttm": False, "is_active": True, "groupby": True, "filterable": True, "expression": None, **what}
                        for key, what in ds["columns"].items()],
            "metrics": [{"metric_name": key, "verbose_name": None, "metric_type": None, "expression": sql, "description": None}
                        for key, sql in {"count": "COUNT(*)", **ds.get("metrics", {})}.items()]} for name, ds in DATASETS.items()},
        "chart": {f"charts/{name}.yaml": {
            "slice_name": title, "viz_type": form["viz_type"], "params": form, "query_context": None, "cache_timeout": None, "description": None,
            "certified_by": None, "certification_details": None, "uuid": fixed(f"chart/{name}"), "dataset_uuid": fixed(f"dataset/{dataset}"),
            "version": "1.0.0"} for name, (title, dataset, form) in CHARTS.items()},
        "dashboard": {"dashboards/proving_ground.yaml": dashboard()}}


def bundle(kind, connection=CONNECTION["uuid"]):
    """The ZIP file that Superset imports datasets, charts or the dashboard from: with everything that these need."""
    import yaml

    kinds = ("database", "dataset", "chart", "dashboard")
    out, content = io.BytesIO(), files(connection)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        def add(name, what):
            zf.writestr(f"proving_ground/{name}", yaml.safe_dump(what, sort_keys=False, allow_unicode=True))
        add("metadata.yaml", {"version": "1.0.0", "type": {"dataset": "SqlaTable", "chart": "Slice", "dashboard": "Dashboard"}[kind],
                              "timestamp": "2026-12-28T00:00:00+00:00"})
        for one in kinds[:kinds.index(kind) + 1]:
            for name, what in content[one].items():
                add(name, what)
    return out.getvalue()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=SUPERSET_URL, help="where Superset answers (%(default)s)")
    ap.add_argument("--write", metavar="FILE", help="only write the ZIP file, to import it by hand. Charts that are there stay as they are then")
    a = ap.parse_args()
    if a.write:
        with open(a.write, "wb") as fh:
            fh.write(bundle("dashboard"))
        print(f"written to {a.write}")
        return
    import requests

    session = requests.Session()
    try:
        r = session.post(f"{a.url}/api/v1/security/login", json={"username": USERNAME, "password": PASSWORD, "provider": "db", "refresh": True})
    except requests.ConnectionError:
        sys.exit(f"Superset does not answer at {a.url}. `docker compose up -d superset trino` starts it, and --url says where else it is")
    if r.status_code == 401:
        sys.exit(f"Superset refused the password of the user {USERNAME}. It is taken from the environment\n"
                 "variable SUPERSET_ADMIN_PASSWORD (default: admin). Set it to the value in your .env file.")
    session.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    session.headers.update({"X-CSRFToken": session.get(f"{a.url}/api/v1/security/csrf_token/").json()["result"], "Referer": a.url})
    there = session.get(f"{a.url}/api/v1/database/", params={"q": "(page_size:100)"}).json()["result"]
    connection = next((db["uuid"] for db in there if db["database_name"] == CONNECTION["database_name"]), CONNECTION["uuid"])
    for kind in ("dataset", "chart", "dashboard"):
        r = session.post(f"{a.url}/api/v1/{kind}/import/", data={"overwrite": "true"},
                         files={"formData": (f"{kind}.zip", bundle(kind, connection), "application/zip")})
        if r.status_code >= 400:
            sys.exit(f"Superset did not import the {kind}s ({r.status_code}): " + (
                r.text[:1000] if "json" in r.headers.get("Content-Type", "") else
                "`docker compose logs superset` says why. To make a connection to Trino, Superset has to reach it, so Trino has to be running, too"))
        print(f"{kind}s: imported")
    print(f"{a.url}/superset/dashboard/{SLUG}/")


if __name__ == "__main__":
    main()
