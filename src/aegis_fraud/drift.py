"""Versioned training histograms and PSI over recent operational scores."""

from bisect import bisect_right
from collections.abc import Iterable
from math import log
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

THRESHOLD = 0.20
WINDOW = 1000
EPSILON = 1e-6


class Distribution(BaseModel):
    cuts: list[float]
    counts: list[int]

    @model_validator(mode="after")
    def validate_histogram(self) -> Self:
        if (
            len(self.cuts) + 1 != len(self.counts)
            or self.cuts != sorted(set(self.cuts))
            or min(self.counts) < 0
            or not sum(self.counts)
        ):
            raise ValueError("Invalid training histogram")
        return self

    @classmethod
    def fit(cls, values: Iterable[float]) -> Self:
        data = sorted(values)
        # Keep ties together. A cut belongs to its right bin.
        cuts = sorted({data[len(data) * i // 10] for i in range(1, 10)})
        return cls(cuts=cuts, counts=histogram(cuts, data))


class Baseline(BaseModel):
    amount_bob: Distribution
    model_score: Distribution


def histogram(cuts: list[float], values: Iterable[float]) -> list[int]:
    counts = [0] * (len(cuts) + 1)
    for value in values:
        counts[bisect_right(cuts, value)] += 1
    return counts


def proportions(counts: list[int]) -> list[float]:
    n = sum(counts)
    weights = [max(value / n, EPSILON) for value in counts]
    total = sum(weights)
    return [w / total for w in weights]


def psi(expected: list[int], actual: list[int]) -> float:
    return sum(
        (q - p) * log(q / p)
        for p, q in zip(proportions(expected), proportions(actual), strict=True)
    )


class Drift(BaseModel):
    psi: float
    cuts: list[float]
    training_counts: list[int]
    recent_counts: list[int]


class Health(BaseModel):
    model_version: str
    status: Literal["baseline_missing", "no_data", "stable", "alert"]
    threshold: float = THRESHOLD
    window: int = WINDOW
    sample_size: int
    training_size: int
    metrics: dict[str, Drift] = Field(default_factory=dict)
    alerts: list[str] = Field(default_factory=list)


def monitor(version: str, baseline: Baseline | None, rows: list[tuple[float, float]]) -> Health:
    report = Health(
        model_version=version,
        sample_size=len(rows),
        training_size=sum(baseline.amount_bob.counts) if baseline else 0,
        status="baseline_missing" if baseline is None else "no_data",
    )
    if not rows or baseline is None:
        return report
    for i, (name, ref) in enumerate(
        (("amount_bob", baseline.amount_bob), ("model_score", baseline.model_score))
    ):
        actual = histogram(ref.cuts, (row[i] for row in rows))
        value = psi(ref.counts, actual)
        report.metrics[name] = Drift(
            psi=value, cuts=ref.cuts, training_counts=ref.counts, recent_counts=actual
        )
        if value >= THRESHOLD:
            report.alerts.append(name)
    report.status = "alert" if report.alerts else "stable"
    return report
