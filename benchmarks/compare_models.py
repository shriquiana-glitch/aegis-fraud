"""Shadow the frozen Phase 2 policy on the exact Phase 4 test decisions."""

import argparse
import json
from pathlib import Path

import lightgbm as lgb
import numpy as np
from sklearn.metrics import auc, precision_recall_curve

from aegis_fraud.engine import DEFAULT_MODEL, Artifact
from aegis_fraud.features import Features, History
from aegis_fraud.synthetic import START, generate
from aegis_fraud.train import replay, summarize


def compare(reference: Path) -> dict[str, object]:
    baseline = Artifact.load(reference)
    current = Artifact.load(DEFAULT_MODEL)
    old = lgb.Booster(model_str=baseline.model)
    model = lgb.Booster(model_str=current.model)
    if old.feature_name() != list(Features._fields[:16]):
        raise ValueError("Expected Phase 2 features")
    history = History()
    validation, test = [], []
    for event in generate():
        tx = event.transfer
        day = (tx.timestamp - START).days
        if day < 28:
            history.attempt(tx)
            history.settle(tx, tx.timestamp)
        elif day < 32:
            validation.append(event)
        else:
            test.append(event)
    replay(model, history, validation, current.threshold)
    rows: list[Features] = []
    scores, blocked, names = replay(model, history, test, current.threshold, observed=rows)
    y = np.asarray(names) != "legitimate"
    predictions = np.asarray(old.predict(np.asarray(rows)[:, :16], num_threads=1))
    rules = np.asarray(
        [any(f.code != "smurfing" for f in row.rules()) for row in rows], dtype=np.bool_
    )
    report: dict[str, object] = {"test": len(rows), "history_policy": current.version}
    for name, artifact, values, flags in (
        ("phase2", baseline, predictions, rules | (predictions >= baseline.threshold)),
        ("phase4", current, scores, blocked),
    ):
        precision, recall, _ = precision_recall_curve(y, values)
        report[name] = {
            "version": artifact.version,
            "threshold": artifact.threshold,
            "model_pr_auc": float(auc(recall, precision)),
            "hybrid": summarize(y, flags),
            "recall_by_scenario": {
                scenario: float(flags[np.asarray(names) == scenario].mean())
                for scenario in sorted(set(names) - {"legitimate"})
            },
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    args = parser.parse_args()
    data = json.dumps(compare(args.reference), indent=2)
    Path("docs/shadow-comparison.json").write_text(data + "\n", encoding="utf-8")
    print(data)
