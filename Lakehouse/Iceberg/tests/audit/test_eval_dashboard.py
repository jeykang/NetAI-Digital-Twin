"""The dashboard over the eval tables: what its charts and filters ask for is there, and all of it reaches Superset. The queries
themselves run in test_land_runs.py, which has the tables. Superset says nothing about most of these errors: a filter on a column
that a chart does not have is left out, and an import leaves charts that are there as they were."""
import io
import json
import runpy
import sys
import zipfile
from types import SimpleNamespace

import pytest

from .contracts import LAKEHOUSE, expect

yaml = pytest.importorskip("yaml")
SCRIPT = str(LAKEHOUSE / "superset/build_eval_import.py")


@pytest.fixture(scope="module")
def program():
    return SimpleNamespace(**runpy.run_path(SCRIPT))


def _asked(form):
    """(columns that a chart shows, all that it asks for, measures stored with the dataset that it uses)"""
    groups = form.get("groupby") or []
    shown = [*form.get("all_columns", []), *([groups] if isinstance(groups, str) else groups), *([form["x_axis"]] if "x_axis" in form else [])]
    measures = [m for m in (*form.get("metrics", []), form.get("metric"), form.get("timeseries_limit_metric")) if m]
    asked = [*shown, *(json.loads(by)[0] for by in form.get("order_by_cols", [])), *(m["column"]["column_name"] for m in measures if isinstance(m, dict))]
    return shown, asked, [m for m in measures if isinstance(m, str)]


def _reached(program, name):
    """The charts that a filter works on."""
    _, _, tab, leaves, _, _ = program.FILTERS[name]
    return [what for row in program.TABS[tab][1] for what, _, _ in row if what != "text" and what not in leaves]


def test_a_chart_asks_for_columns_that_its_query_has(program):
    for name, (title, dataset, form) in program.CHARTS.items():
        there = program.DATASETS[dataset]
        shown, asked, stored = _asked(form)
        expect(shown and set(asked) <= set(there["columns"]), f"{name} asks for {set(asked) - set(there['columns'])}")
        expect(set(stored) <= set(there.get("metrics", {})), f"{name} asks for the measures {stored}")
        looks = {*form.get("column_config", {}), *(c["column"] for c in form.get("conditional_formatting", []))}
        expect(looks <= set(shown), f"{name} says how {looks - set(shown)} look, and does not show them")
        expect(title and len(shown) == len(set(shown)), f"{name}: {shown}")


def test_a_filter_and_a_click_work_on_every_chart_that_they_reach(program):
    """Superset leaves a filter out, without a word, where the dataset has no such column."""
    expect({name: _reached(program, name) for name in program.FILTERS} == {
        "Verdict": ["verdict_classes", "verdict_scenes"], "Who fails": ["verdict_scenes"],
        "Suite": ["failed_by_class", "score_by_class", "policy_classes"], "Comparison": ["comparison_classes"]}, "a filter reaches other charts")
    for name, (dataset, column, _, _, newest, _) in program.FILTERS.items():
        expect(column in program.DATASETS[dataset]["columns"] and (newest is None or newest in program.DATASETS[dataset]["metrics"]), name)
        for chart in _reached(program, name):
            expect(column in program.DATASETS[program.CHARTS[chart][1]]["columns"], f"{name} says nothing to {chart}")
    for clicked, others in program.CLICKS.items():
        shown = set(_asked(program.CHARTS[clicked][2])[0])
        for other in others:
            both = shown & set(program.DATASETS[program.CHARTS[other][1]]["columns"])
            expect("class_name" in both, f"a click on a class in {clicked} does not reach {other}")


def test_every_chart_is_on_the_dashboard_once(program):
    board = program.dashboard()
    layout = {key: node for key, node in board["position"].items() if isinstance(node, dict)}
    placed = [node["meta"] for node in layout.values() if node["type"] == "CHART"]
    expect(sorted(meta["chartId"] for meta in placed) == sorted(program.NUMBER_OF.values()) and
           {meta["uuid"] for meta in placed} == {program.fixed(f"chart/{name}") for name in program.CHARTS}, f"{placed}")
    for key, node in layout.items():
        expect(all(key == layout[child]["parents"][-1] for child in node.get("children", [])), f"{key} and its children do not agree")
        if node["type"] == "ROW":
            expect(sum(layout[child]["meta"]["width"] for child in node["children"]) == 12, f"{key} is not as wide as the page")
    numbers = set(program.NUMBER_OF.values())
    meta = board["metadata"]
    for rule in meta["native_filter_configuration"]:
        expect(set(rule["scope"]["excluded"]) < numbers and set(rule["scope"]["rootPath"]) <= set(layout), f"{rule}")
        # shown as chosen and not used: without this, the charts mix all verdicts until somebody presses a button
        expect(rule["requiredFirst"] == rule["controlValues"]["defaultToFirstItem"] == (not rule["controlValues"]["multiSelect"]), f"{rule}")
    clicks = {k: numbers - set(rule["crossFilters"]["scope"]["excluded"]) for k, rule in meta["chart_configuration"].items()}
    expect({k: v for k, v in clicks.items() if v} == {str(program.NUMBER_OF["verdict_classes"]): {program.NUMBER_OF["verdict_scenes"]}}, f"{clicks}")
    expect(board["published"], "nobody but its owner would see it")


def test_an_import_finds_what_was_imported_before(program):
    ids = [what["uuid"] for kind in ("dataset", "chart", "dashboard") for what in program.files()[kind].values()]
    expect(len(ids) == len(set(ids)) == len(program.DATASETS) + len(program.CHARTS) + 1, f"{ids}")
    expect(runpy.run_path(SCRIPT)["files"]() == program.files(), "other ids each time: every import would add all charts once more")
    expect(program.fixed("dashboard") == "80f27548-089a-593d-b30e-138eab411e43", "a Superset that has the dashboard would get a second one")


def test_the_answers_have_a_colour_and_the_dashboard_explains_them(program, evaluation):
    """A word that the programs no longer use would lose its colour, and nobody would see why."""
    import compare_suites
    import gate

    for chart, known in (("verdicts", gate.EXIT), ("comparisons", compare_suites.EXIT)):
        coloured = {rule["targetValue"] for rule in program.CHARTS[chart][2]["conditional_formatting"] if rule["column"] == "verdict"}
        expect(coloured and coloured <= set(known), f"{chart}: {coloured - set(known)} is no verdict")
        explained = program.DATASETS[chart]["columns"]["verdict"]["description"]
        expect(all(word in explained for word in known), f"{chart}: {explained}")


def test_the_classes_have_the_names_of_the_scorecard(program, evaluation):
    import classes

    expect(program.ASPECTS == {aspect: name for aspect, (name, _) in classes.ASPECTS.items()} and classes.ALL == "all", f"{program.ASPECTS}")
    unknown = program.DATASETS["verdict_scenes"]["sql"].count(f"'{classes.NOT_KNOWN}'")
    expect(unknown == 2, "a clip of which nothing is known is in another class than in the table")


class _Superset:
    """In the place of requests.Session: remembers what is sent."""
    connections, refuses, last = (), None, SimpleNamespace(sent=[])

    def __init__(self):
        self.headers, self.sent = {}, []
        type(self).last = self

    def _answer(self, status=200, kind="application/json", text="", **body):
        return SimpleNamespace(status_code=status, headers={"Content-Type": kind}, text=text, json=lambda: body)

    def get(self, url, **_):
        return self._answer(result=[{"database_name": name, "uuid": of} for name, of in self.connections] if url.endswith("/database/") else "fixture")

    def post(self, url, json=None, data=None, files=None):
        if url.endswith("/login"):
            return self._answer(access_token="fixture")
        kind = url.split("/")[-3]
        with zipfile.ZipFile(io.BytesIO(files["formData"][1])) as zf:
            self.sent.append((kind, data, {name.split("/", 1)[1]: yaml.safe_load(zf.read(name)) for name in zf.namelist()}))
        return self._answer(*self.refuses[1:]) if self.refuses and self.refuses[0] == kind else self._answer()


@pytest.fixture
def superset(program, monkeypatch):
    """superset(connections, refuses): run the program against such a Superset, and return what it was sent."""
    def run(connections=(), refuses=None, args=()):
        session = type("Session", (_Superset,), {"connections": connections, "refuses": refuses})
        monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=session))
        monkeypatch.setattr(sys, "argv", [SCRIPT, *args])
        program.main()
        return session.last.sent
    return run


def test_what_is_there_is_replaced_kind_by_kind(superset, program):
    """Superset replaces only what an import is about: with the dashboard alone, charts that are there would stay as they were."""
    sent = superset()
    expect([(kind, data) for kind, data, _ in sent] == [(kind, {"overwrite": "true"}) for kind in ("dataset", "chart", "dashboard")], f"{sent}")
    for (kind, _, files), (about, folders) in zip(sent, (("SqlaTable", ("databases", "datasets")), ("Slice", ("databases", "datasets", "charts")),
                                                         ("Dashboard", ("databases", "datasets", "charts", "dashboards")))):
        expect(files.pop("metadata.yaml")["type"] == about and {name.split("/")[0] for name in files} == set(folders), f"{kind}: {sorted(files)}")
        of = {what["uuid"]: what for what in files.values()}
        expect(all(what["database_uuid"] in of for name, what in files.items() if name.startswith("datasets/")), "a dataset without its connection")
        expect(all(what["dataset_uuid"] in of for name, what in files.items() if name.startswith("charts/")), "a chart without its dataset")


def test_the_connection_that_is_there_is_used(superset, program):
    """By its name: two connections of one name are an error, and only the person who made it knows its password."""
    for there, want in (((), program.CONNECTION["uuid"]), ((("Other", "1"),), program.CONNECTION["uuid"]), ((("Other", "1"), ("Trino", "2")), "2")):
        used = {what["database_uuid"] for _, _, files in superset(there) for name, what in files.items() if name.startswith("datasets/")}
        expect(used == {want}, f"{there}: {used}")


def test_a_refused_import_is_an_error(superset):
    with pytest.raises(SystemExit) as end:
        superset(refuses=("chart", 422, "application/json", "charts/x.yaml: not good"))
    expect("did not import the charts (422)" in str(end.value.code) and "not good" in str(end.value.code), f"{end.value.code}")
    with pytest.raises(SystemExit) as end:
        superset(refuses=("dataset", 500, "text/html", "<!doctype html>"))
    expect("Trino has to be running" in str(end.value.code) and "<!doctype" not in str(end.value.code), f"{end.value.code}")


def test_it_says_when_superset_is_not_there(program, monkeypatch):
    pytest.importorskip("requests")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")
    monkeypatch.setattr(sys, "argv", [SCRIPT, "--url", "http://127.0.0.1:9"])
    with pytest.raises(SystemExit, match="Superset does not answer at http://127.0.0.1:9"):
        program.main()


def test_the_file_to_import_by_hand_has_all_of_it(superset, program, tmp_path):
    superset(args=["--write", str(tmp_path / "all.zip")])
    with zipfile.ZipFile(tmp_path / "all.zip") as zf:
        expect(len(zf.namelist()) == 1 + 1 + len(program.DATASETS) + len(program.CHARTS) + 1, f"{zf.namelist()}")
