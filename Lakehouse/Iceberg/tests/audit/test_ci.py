"""CI must not pass because tests were switched off."""
import os
import re
import shutil
import subprocess
import sys

import pytest

from .contracts import LAKEHOUSE, expect

SKIPS = """
import pytest
{line}
def test_needs_a_package():
    pytest.importorskip("a_package_nobody_has")
def test_runs():
    pass
"""


@pytest.mark.parametrize("line", ["", 'pytest.importorskip("a_package_nobody_has")'], ids=["in a test", "in the module"])
def test_a_skip_nobody_has_allowed_is_a_failure(tmp_path, line):
    shutil.copy(LAKEHOUSE / "tests/conftest.py", tmp_path)
    (tmp_path / "test_it.py").write_text(SKIPS.format(line=line))

    def passes(allowed):
        env = {k: v for k, v in os.environ.items() if k != "SKIPS_ALLOWED"}
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(tmp_path), str(tmp_path)],
                             env=env if allowed is None else {**env, "SKIPS_ALLOWED": allowed}, capture_output=True, text=True)
        fine = run.returncode in (0, 5)                         # 5: the module has skipped itself, so nothing was left to run
        expect(fine or "a_package_nobody_has" in run.stdout, f"it does not say what is missing: {run.stdout}")
        return fine

    expect(passes(None), "on a developer's machine, a test may be skipped")
    expect(passes("pyspark|a_package"), "a skip that is allowed counts as failed")
    expect(not passes("pyspark") and not passes(""), "a test that is switched off goes unseen")


def _jobs():
    import yaml

    return yaml.safe_load((LAKEHOUSE.parents[1] / ".github/workflows/lakehouse-ci.yml").read_text(encoding="utf-8"))["jobs"]


def test_what_one_job_may_skip_another_one_has_to_run():
    """Two jobs run all tests. What neither has: a clone with the whole history, and AlpaSim, for which there is a third."""
    whole = [set(job["env"]["SKIPS_ALLOWED"].split("|")) for job in _jobs().values() if any("pytest tests/ " in step.get("run", "") for step in job["steps"])]
    expect(len(whole) == 2 and set.intersection(*whole) == {"ALPASIM_PYTHON", "Git history"}, f"nobody runs what needs {set.intersection(*whole)}")


def test_every_example_that_needs_no_dataset_is_run():
    """The gates and comparisons on synthetic clips. Nobody else would notice if one of them came to another verdict."""
    run = " ".join(step.get("run", "") for step in _jobs()["proving-ground"]["steps"])
    for folder, program in (("gates", "gate.py"), ("comparisons", "compare_suites.py")):
        names = [path.stem for path in (LAKEHOUSE / "evaluation" / folder).glob("synthetic*.yaml")]
        expect(len(names) == 2 and all(f"evaluation/{program} {name} --expect " in run for name in names), f"not in the job proving-ground: {names}")
        pages = re.search(folder + r"/\{([a-z,-]+)\}", run)
        expect(pages and set(pages.group(1).split(",")) == set(names), f"nobody looks for the pages of all {names}")


def test_what_needs_alpasim_is_run_where_it_is_installed():
    """All other jobs may skip these tests. A file that is missing here would never run, and nobody would see it."""
    run = " ".join(step.get("run", "") for step in _jobs()["proving-ground"]["steps"]).split()
    need = {f"tests/audit/{path.name}" for path in (LAKEHOUSE / "tests/audit").glob("test_*.py")
            if "ALPASIM_PYTHON" in path.read_text(encoding="utf-8")} - {"tests/audit/test_ci.py"}
    expect(len(need) >= 3 and need <= set(run), f"not in the job proving-ground: {need - set(run)}")
