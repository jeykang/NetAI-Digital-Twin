"""ROC area is the probability of a cross-class win, with half credit for ties."""

import ast
import inspect
import random

import pytest

from .contracts import LAKEHOUSE, expect, known_issue

PROGRAMS = """
bevfusion/agent_conflict_test bevfusion/agent_conflict_test2
nvidia_ingestion/battery_investigate nvidia_ingestion/perceptual_axis_analysis
nvidia_ingestion/union_validate nvidia_ingestion/validity_battery
planning/alpamayo/coc_gate planning/alpamayo/gate_runner planning/alpamayo/mistake_confirm
planning/alpamayo/pdms_planner_gate planning/alpamayo/reasoned_gate planning/alpamayo/struggle_gate
planning/axis_battery planning/cosmos3_reason/analyze_axis planning/cosmos3_reason/gate_runner
planning/cosmos3_reason/score_review planning/obstacle_conflict_test planning/pdms_test
""".split()


def auc_function(program):
    if program == "nvidia_ingestion/validity_battery":
        from nvidia_ingestion.validity_battery import auc

        return auc
    # Some entry scripts load checkpoints or contact storage at import time.
    # Isolate their numerical functions, including helpers, without executing the driver.
    path = (LAKEHOUSE / program).with_suffix(".py")
    tree = ast.parse(path.read_text())
    selected = {"auc"}
    functions = {f.name: f for f in tree.body if isinstance(f, ast.FunctionDef)}
    pending = ["auc"]
    while pending:
        function = functions[pending.pop()]
        helpers = {
            n.id for n in ast.walk(function) if isinstance(n, ast.Name)
        } & functions.keys()
        pending.extend(helpers - selected)
        selected.update(helpers)
    source = ast.Module(
        [f for name, f in functions.items() if name in selected], type_ignores=[]
    )
    uses_numpy = any(isinstance(n, ast.Name) and n.id == "np" for n in ast.walk(source))
    env = {"np": pytest.importorskip("numpy")} if uses_numpy else {}
    exec(compile(source, str(path), "exec"), env)
    return env["auc"]


def measured(function, pairs):
    parameters = list(inspect.signature(function).parameters)
    if len(parameters) == 1:
        value = function(pairs)
    elif parameters[0] == "rows":
        value = function(
            [{"score": score, "ood": label} for score, label in pairs], "score"
        )
    else:
        scores, labels = zip(*pairs)
        value = function(list(scores), list(labels))
    return value[0] if isinstance(value, tuple) else value


@pytest.mark.parametrize("program", PROGRAMS)
@known_issue("M15")
def test_auc_equals_cross_class_win_probability(program):
    function = auc_function(program)
    rng = random.Random(20261201)
    examples = [
        [(1.0, False), (1.0, True)],
        [
            (0.121, False),
            (0.122, True),
        ],  # Distinct inputs remain ordered at full precision.
    ]
    for _ in range(32):
        labels = [True, False] + [
            rng.choice([True, False]) for _ in range(rng.randrange(14))
        ]
        examples.append([(rng.choice([-2, 0, 0.25, 1, 3]), label) for label in labels])
    failures = []
    for index, pairs in enumerate(examples):
        wins = [
            (1 if x > y else 0.5 if x == y else 0)
            for x, positive in pairs
            if positive
            for y, negative in pairs
            if not negative
        ]
        expected = sum(wins) / len(wins)
        shuffled = rng.sample(pairs, k=len(pairs))
        for order in (pairs, pairs[::-1], shuffled):
            actual = measured(function, order)
            if actual != pytest.approx(expected):
                failures.append((index, expected, actual))
    expect(not failures, f"ROC AUC differs from pairwise probability: {failures[:1]}")
