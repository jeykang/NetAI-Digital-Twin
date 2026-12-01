from pathlib import Path

import pytest


LAKEHOUSE = Path(__file__).resolve().parents[2]


class ContractViolation(AssertionError):
    """Only a measured contract violation may satisfy an expected failure."""


def known_issue(identifier):
    return pytest.mark.xfail(reason=identifier, strict=True, raises=ContractViolation)


def expect(condition, message):
    if not condition:
        raise ContractViolation(message)
