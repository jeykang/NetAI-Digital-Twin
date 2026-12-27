import os
import pathlib
import re
import sys

import pytest

# Make the repo root importable so `nvidia_ingestion` / `kaist_ingestion` resolve
# regardless of pytest's rootdir insertion mode.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

# For CI: a pattern for the reasons for which a test may be skipped, or "" for none. Every other
# skip is a failure there. Without this, a missing package turns tests off and nobody sees it.
SKIPS_ALLOWED = os.environ.get("SKIPS_ALLOWED")


def _unless_allowed(report):
    if SKIPS_ALLOWED is None or report.outcome != "skipped" or hasattr(report, "wasxfail"):
        return
    reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
    if not SKIPS_ALLOWED or not re.search(SKIPS_ALLOWED, reason):
        report.outcome = "failed"
        report.longrepr = f"{reason}\nIn this run, nothing may be skipped for that (SKIPS_ALLOWED={SKIPS_ALLOWED!r})"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport():
    _unless_allowed((yield).get_result())


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report():
    _unless_allowed((yield).get_result())
