# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Small, dependency-free statistics for routing evaluations.

Clopper-Pearson
intervals for pass shares and a paired bootstrap for the difference between two
arms on the same items. The bootstrap uses a fixed seed so a rerun of the same
results prints the same interval.
"""
from __future__ import annotations

import math
import random
from typing import Sequence


def _binom_cdf(k: int, n: int, p: float) -> float:
    if p <= 0:
        return 1.0
    if p >= 1:
        return 0.0 if k < n else 1.0
    total = 0.0
    log_p, log_q = math.log(p), math.log1p(-p)
    for i in range(0, k + 1):
        total += math.exp(math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q)
    return min(1.0, total)


def clopper_pearson(successes: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Exact two-sided interval for a binomial share."""
    if n <= 0:
        return 0.0, 1.0
    alpha = 1 - confidence

    def solve(target: float, k: int) -> float:
        lo, hi = 0.0, 1.0
        for _ in range(80):
            mid = (lo + hi) / 2
            if _binom_cdf(k, n, mid) > target:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2

    lower = 0.0 if successes == 0 else solve(1 - alpha / 2, successes - 1)
    upper = 1.0 if successes == n else solve(alpha / 2, successes)
    return lower, upper


def paired_difference(candidate: Sequence[int], incumbent: Sequence[int], *, resamples: int = 4000, confidence: float = 0.95, seed: int = 20261125) -> tuple[float, float, float]:
    """(observed difference, lower, upper) of candidate minus incumbent pass rate, in points."""
    if len(candidate) != len(incumbent) or not candidate:
        raise ValueError("paired arms need the same, non-empty item list")
    n = len(candidate)
    pairs = list(zip(candidate, incumbent))
    observed = 100.0 * (sum(candidate) - sum(incumbent)) / n
    rng = random.Random(seed)
    diffs = []
    for _ in range(resamples):
        sample = [pairs[rng.randrange(n)] for _ in range(n)]
        diffs.append(100.0 * sum(c - i for c, i in sample) / n)
    diffs.sort()
    tail = (1 - confidence) / 2
    lower = diffs[int(math.floor(tail * resamples))]
    upper = diffs[min(resamples - 1, int(math.ceil((1 - tail) * resamples)) - 1)]
    return observed, lower, upper


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(math.ceil(q * len(ordered))) - 1))
    return ordered[index]
