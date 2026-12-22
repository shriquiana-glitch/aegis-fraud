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

from .bolivia import assess
from .drift import Baseline, Distribution
from .engine import DEFAULT_MODEL, Artifact
from .features import Features, History
from .schema import LocalRisk, Policy
from .synthetic import START, Event, generate

type Labels = NDArray[np.bool_]
type Scores = NDArray[np.float64]


def summarize(y: Labels, blocked: Labels) -> dict[str, object]:
    return {
        "precision": float(precision_score(y, blocked, zero_division=0)),
        "recall": float(recall_score(y, blocked, zero_division=0)),
        "confusion_matrix": confusion_matrix(y, blocked, labels=[False, True]).tolist(),
    }


def replay(
    model: lgb.Booster,
    history: History,
    events: list[Event],
    threshold: float,
    audit: Counter[str] | None = None,
    observed: list[Features] | None = None,
    local: list[LocalRisk] | None = None,
) -> tuple[Scores, Labels, list[str]]:
    """Only allowed transfers settle in the simulated evaluation stream."""
    scores = np.empty(len(events), dtype=np.float64)
    blocked = np.zeros(len(events), dtype=np.bool_)
    scenarios: list[str] = []
    # Each collector and relay starts empty. Only actual settlements fund later legs.
    balances: Counter[str] = Counter()
    policy = Policy.initial(threshold) if local is not None else None
    for event in events:
        tx = event.transfer
        if event.requires_credit:
            available = balances[tx.sender]
            if available <= 0:
                if audit is not None:
                    audit["suppressed_unfunded"] += 1
                continue
            tx = tx.model_copy(
                update={
                    "available_balance_minor": available,
                    "amount_minor": min(tx.amount_minor, available),
                }
            )
        i = len(scenarios)
        scenarios.append(event.scenario)
        row = history.read(tx)
        if local is not None and policy is not None:
            local.append(assess(tx, row, policy, history))
        if observed is not None:
            observed.append(row)
        scores[i] = np.asarray(model.predict(np.asarray([row]), num_threads=1))[0]
        blocked[i] = bool(row.rules()) or scores[i] >= threshold
        if audit is not None and event.scenario == "mule":
            category = (
                "no_credits"
                if not row.sender_sources_10m
                else ("fan_in" if row.sender_sources_10m >= 3 else "one_or_two_sources")
            )
            audit[category] += 1
            if blocked[i]:
                audit[category + "_blocked"] += 1
        history.attempt(tx)
        if not blocked[i]:
            history.settle(tx, tx.timestamp)
            balances[tx.recipient] += tx.amount_minor
            if event.requires_credit:
                balances[tx.sender] -= tx.amount_minor
    return scores[: len(scenarios)], blocked[: len(scenarios)], scenarios


def choose_threshold(model: lgb.Booster, history: History, events: list[Event]) -> float:
    def objective(t: float) -> tuple[float, float, float]:
        _, blocked, scenarios = replay(model, history.fork(), events, t)
        y = np.asarray(scenarios) != "legitimate"
        # Prefer a validation false-positive rate <= 0.30%, then maximize F1.
        excess = max(0.0, float(blocked[~y].mean()) - 0.003)
        return -excess, float(f1_score(y, blocked, zero_division=0)), t

    return max((0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.95), key=objective)


def train(output: Path, seed: int = 42, days: int = 40, daily: int = 1500) -> dict[str, object]:
    if days < 10:
        raise ValueError("Use at least ten days for chronological splits")
    history = History()
    events = list(generate(seed, days, daily))
    offsets = [(event.transfer.timestamp - START).days for event in events]
    a = offsets.index(days * 7 // 10)
    b = offsets.index(days * 8 // 10)
    y = np.asarray([event.fraud for event in events], dtype=np.bool_)
    # Historical training records are treated as completed transfers.
    rows: list[Features] = []
    for event in events[:a]:
        tx = event.transfer
        rows.append(history.read(tx))
        history.attempt(tx)
        history.settle(tx, tx.timestamp)
    x = np.asarray(rows, dtype=np.float64)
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
    threshold = choose_threshold(model, history, events[a:b])
    baseline = Baseline(
        amount_bob=Distribution.fit(r.amount_bob for r in rows),
        model_score=Distribution.fit(np.asarray(model.predict(x, num_threads=1)).tolist()),
    )
    artifact = Artifact(threshold=threshold, model=model.model_to_string(), baseline=baseline)
    _, validation, validation_scenarios = replay(model, history, events[a:b], threshold)
    audit: Counter[str] = Counter()
    observed: list[Features] = []
    local: list[LocalRisk] = []
    scores, blocked, scenarios = replay(
        model, history, events[b:], threshold, audit, observed, local
    )
    test = np.asarray(scenarios) != "legitimate"
    policy = Policy.initial(threshold)
    # Shadow step-up decisions on the same approval history. Assume all challenges pass.
    challenged = np.asarray(
        [
            not denied and bool(row.challenges(float(value), policy) or risk.signals)
            for row, value, denied, risk in zip(observed, scores, blocked, local, strict=True)
        ],
        dtype=np.bool_,
    )
    actions = {
        name: {
            "block": int((blocked & mask).sum()),
            "challenge": int((challenged & mask).sum()),
            "allow": int((~(challenged | blocked) & mask).sum()),
            "intervention_rate": float((challenged | blocked)[mask].mean()),
        }
        for name in sorted(set(scenarios))
        for mask in [np.asarray(scenarios) == name]
    }
    precision, recall, _ = precision_recall_curve(test, scores)
    report: dict[str, object] = {
        "version": artifact.version,
        "baseline": baseline.model_dump(),
        "seed": seed,
        "days": days,
        "daily": daily,
        "counts": {"train": a, "validation": len(validation), "test": len(test)},
        "threshold": threshold,
        "policy": policy.model_dump(mode="json"),
        "actions": actions,
        "local_signals": dict(Counter(signal.code for risk in local for signal in risk.signals)),
        "validation": summarize(np.asarray(validation_scenarios) != "legitimate", validation),
        "mule_settlement_audit": dict(audit),
        "test_scenarios": dict(Counter(scenarios)),
        "model": {
            **summarize(test, scores >= threshold),
            "pr_auc_trapezoidal": float(auc(recall, precision)),
            "average_precision": float(average_precision_score(test, scores)),
        },
        "hybrid": summarize(test, blocked),
        "hybrid_recall_by_scenario": {
            name: float(blocked[np.asarray(scenarios) == name].mean())
            for name in sorted(set(scenarios) - {"legitimate"})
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
