"""What the drives that were seen say about all others: an interval for a mean, or for the difference between two groups of drives,
and how many drives it takes.

gate.py and compare_suites.py decide by these intervals. For the classes of clips they use wider ones, because they show many at once."""
from __future__ import annotations

import math
from statistics import NormalDist
from typing import Sequence, Tuple

import numpy as np

# How many standard errors away from the observed mean the interval ends. See interval().
CRITICAL, FEWEST_DRIVES = 2.15, 40
FEWEST_OF_TWO = 30      # in each of two groups, for between() to be wrong as rarely as it says


def distance(d: np.ndarray, mean: float) -> float:
    """How many standard errors the differences `d` lie above the hypothesis that their true mean is `mean`.

    The standard error is the larger of two: the one of the differences as they are, and the one they would
    have if the hypothesis were true. For the second, take the distribution on [-1, 1] that has this mean and makes
    the observed differences most likely. It counts the failures that have to be out there if the candidate is so
    much worse, even if none has been seen. For cases that only fail or do not, this is Tango's test for paired
    shares (Statistics in Medicine 17, 1998)."""
    d = np.asarray(d, float)
    observed, n = d.mean(), len(d)
    if observed > mean:
        return -distance(-d, -mean)
    if observed == mean:
        return 0.0
    if mean >= 1.0:
        return -math.inf
    x, room = d - mean, 1.0 - mean      # of the likeliest distribution, x has the weight 1 / (n (1 - a x))
    low, high = 0.0, 1.0 / room
    with np.errstate(divide="ignore", invalid="ignore"):
        unseen = not (d >= 1.0).any() and np.mean(x / (1.0 - high * x)) < 0.0
        for _ in range(0 if unseen else 60):
            a = (low + high) / 2
            low, high = (a, high) if np.mean(x / (1.0 - a * x)) < 0.0 else (low, a)
    weights = 1.0 / (n * (1.0 - (high if unseen else low) * x))
    expected = float((weights * x * x).sum() + max(0.0, 1.0 - weights.sum()) * room * room)
    return (observed - mean) * math.sqrt(n / max(expected, d.var()))


def interval(d: Sequence[float], critical: float = CRITICAL) -> Tuple[float, float]:
    """The means that the differences do not contradict: a 95% interval for the true difference.

    The usual interval, mean +- 1.96 standard errors, is wrong where it matters most. If a candidate gains a little in
    most drives and crashes in a few, it passes far too often, because the few are easily missed. This one ends
    where distance() reaches CRITICAL. That is somewhat more than 1.96, so that a candidate which is worse by the
    margin passes in at most 2.5% of the cases for any number of drives a pass is given for (fewest_drives), and for any
    distribution of the differences that a search has found (test_gate.py)."""
    d = np.asarray(d, float)

    def upper(d):
        low, high = float(d.mean()), 1.0
        for _ in range(50):
            middle = (low + high) / 2
            low, high = (middle, high) if distance(d, middle) > -critical else (low, middle)
        return high
    return -upper(-d), upper(d)


def of_values(values: Sequence[float], critical: float = CRITICAL) -> Tuple[float, float]:
    """The same for the mean of values between 0 and 1: a share of failed cases, or a score."""
    low, high = interval(2.0 * np.asarray(values, float) - 1.0, critical)
    return max(0.0, (low + 1.0) / 2.0), min(1.0, (high + 1.0) / 2.0)


def between(ours: Sequence[float], theirs: Sequence[float], critical: float = CRITICAL) -> Tuple[float, float]:
    """The same for the mean of `ours` minus the mean of `theirs`, two groups of values between 0 and 1 from different drives.

    Each mean has its own interval. The distances from the means to those ends that shift the difference in the same direction are combined
    like the sides of a right triangle, following Newcombe's method 10 for two shares (Statistics in Medicine 17, 873-890, 1998) and Zou and
    Donner for other means (Statistics in Medicine 27, 1693-1702, 2008). The usual interval adds up the variances that were seen, and so
    reports no uncertainty at all when neither group has a failure.

    With the same critical value and FEWEST_OF_TWO drives in each group, the true difference lies below the interval in at most 2.5% of all
    tries, and above it in at most 2.5%, for shares and for any distribution of scores that a search has found (test_compare_suites.py)."""
    (low, high), (their_low, their_high) = of_values(ours, critical), of_values(theirs, critical)
    mean, their_mean = float(np.mean(ours)), float(np.mean(theirs))
    return (mean - their_mean - math.hypot(mean - low, their_high - their_mean),
            mean - their_mean + math.hypot(high - mean, their_mean - their_low))


def together(n: int) -> float:
    """The critical value with which `n` intervals are all right at the same time in 95% of the cases. Each on its own
    95%, one of twenty would be wrong on average, and that is the one that catches the eye."""
    normal = NormalDist()
    return CRITICAL * normal.inv_cdf(1.0 - 0.025 / max(n, 1)) / normal.inv_cdf(0.975)


def fewest_drives(margin: float, critical: float = CRITICAL) -> int:
    """With fewer drives, a candidate that fails this much more often would too often show no failure at all."""
    return max(FEWEST_DRIVES, math.ceil(critical ** 2 * (1 - margin) / margin - 1e-9))
