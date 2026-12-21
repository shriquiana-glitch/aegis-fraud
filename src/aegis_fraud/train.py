"""Train on early days, select a threshold on validation and evaluate once on test."""

import argparse
import json
from collections import Counter
from pathlib import Path

import lightgbm as lgb
import numpy as np
from numpy.typing import NDArray
from sklearn.metrics import (
    auc,
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_recall_curve,
    precision_score,
    recall_score,
)

from .engine import DEFAULT_MODEL, Artifact
from .features import Features, History
from .synthetic import START, generate

type Labels = NDArray[np.bool_]
type Scores = NDArray[np.float64]


def summarize(y: Labels, blocked: Labels) -> dict[str, object]:
    return {
        "precision": float(precision_score(y, blocked, zero_division=0)),
        "recall": float(recall_score(y, blocked, zero_division=0)),
        "confusion_matrix": confusion_matrix(y, blocked, labels=[False, True]).tolist(),
    }


def choose_threshold(y: Labels, scores: Scores, rules: Labels) -> float:
    def objective(t: float) -> tuple[float, float]:
        return float(f1_score(y, rules | (scores >= t), zero_division=0)), t

    return max((i / 100 for i in range(1, 101)), key=objective)


def train(output: Path, seed: int = 42, days: int = 40, daily: int = 1500) -> dict[str, object]:
    if days < 10:
        raise ValueError("Use at least ten days for chronological splits")
    history = History()
    rows: list[Features] = []
    scenarios: list[str] = []
    offsets: list[int] = []
    for event in generate(seed, days, daily):
        tx = event.transfer
        rows.append(history.read(tx))
        history.record(tx)
        scenarios.append(event.scenario)
        offsets.append((tx.timestamp - START).days)

    a = offsets.index(days * 7 // 10)
    b = offsets.index(days * 8 // 10)
    x = np.asarray(rows, dtype=np.float64)
    y = np.asarray(scenarios) != "legitimate"
    rules = np.asarray([bool(row.rules()) for row in rows[a:]], dtype=np.bool_)
    dataset = lgb.Dataset(x[:a], label=y[:a].astype(int), feature_name=list(Features._fields))
    model = lgb.train(
        {
            "objective": "binary",
            "num_leaves": 15,
            "learning_rate": 0.06,
            "min_data_in_leaf": 25,
            "lambda_l2": 1.0,
            "num_threads": 1,
            "deterministic": True,
            "force_col_wise": True,
            "seed": seed,
            "verbosity": -1,
        },
        dataset,
        num_boost_round=90,
    )
    validation = np.asarray(model.predict(x[a:b], num_threads=1))
    threshold = choose_threshold(y[a:b], validation, rules[: b - a])
    artifact = Artifact(threshold=threshold, model=model.model_to_string())
    test = y[b:]
    scores = np.asarray(model.predict(x[b:], num_threads=1))
    blocked = rules[b - a :] | (scores >= threshold)
    precision, recall, _ = precision_recall_curve(test, scores)
    report: dict[str, object] = {
        "version": artifact.version,
        "seed": seed,
        "days": days,
        "daily": daily,
        "counts": {"train": a, "validation": b - a, "test": len(test)},
        "threshold": threshold,
        "test_scenarios": dict(Counter(scenarios[b:])),
        "model": {
            **summarize(test, scores >= threshold),
            "pr_auc_trapezoidal": float(auc(recall, precision)),
            "average_precision": float(average_precision_score(test, scores)),
        },
        "hybrid": summarize(test, blocked),
        "hybrid_recall_by_scenario": {
            name: float(blocked[np.asarray(scenarios[b:]) == name].mean())
            for name in sorted(set(scenarios[b:]) - {"legitimate"})
        },
    }
    output.mkdir(parents=True, exist_ok=True)
    temporary = output / "model.tmp"
    temporary.write_text(artifact.model_dump_json(), encoding="utf-8")
    temporary.replace(output / DEFAULT_MODEL.name)
    (output / "metrics.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--days", type=int, default=40)
    parser.add_argument("--daily", type=int, default=1500)
    parser.add_argument("--output", type=Path, default=DEFAULT_MODEL.parent)
    args = parser.parse_args()
    print(json.dumps(train(args.output, args.seed, args.days, args.daily), indent=2))


if __name__ == "__main__":
    main()
