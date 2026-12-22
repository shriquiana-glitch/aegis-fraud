"""Deterministic synthetic stress cases. No network calls or operational state."""

import json
from datetime import timedelta
from pathlib import Path
from typing import TypedDict

from aegis_fraud.bolivia import assess
from aegis_fraud.engine import DEFAULT_MODEL, Artifact, Engine
from aegis_fraud.features import History
from aegis_fraud.schema import Transfer
from aegis_fraud.synthetic import START


class Outcome(TypedDict):
    attempts: int
    allow: int
    challenge: int
    block: int
    smurfing_matches: int
    first_intervention: int | None


def deposits(amounts: list[int], spacing: int) -> list[Transfer]:
    return [
        Transfer(
            transaction_id=f"case-{i}",
            sender=f"payer-{i}",
            device=f"mobile-{i}",
            recipient="collector",
            channel="qr",
            amount_minor=amount,
            timestamp=START + timedelta(hours=12, seconds=i * spacing),
            recipient_created_at=START - timedelta(days=120),
            available_balance_minor=200000,
        )
        for i, amount in enumerate(amounts)
    ]


def evaluate(engine: Engine, transfers: list[Transfer]) -> Outcome:
    history = History()
    outcome: Outcome = {
        "attempts": len(transfers),
        "allow": 0,
        "block": 0,
        "challenge": 0,
        "smurfing_matches": 0,
        "first_intervention": None,
    }
    for i, tx in enumerate(transfers, 1):
        row = history.read(tx)
        rules = history.policy_rules(tx, row, engine.policy)
        context = assess(tx, row, engine.policy, history)
        result = engine.batch([(tx, row)], [rules], [context])[0]
        if result.recommendation == "allow":
            outcome["allow"] += 1
        elif result.recommendation == "challenge":
            outcome["challenge"] += 1
        else:
            outcome["block"] += 1
        if result.recommendation != "allow" and outcome["first_intervention"] is None:
            outcome["first_intervention"] = i
        outcome["smurfing_matches"] += int(any(r.code == "smurfing" for r in rules))
        history.attempt(tx)
        # Shadow replays assume these historical deposits actually posted.
        history.settle(tx, tx.timestamp)
    return outcome


def campaigns() -> dict[str, list[Transfer]]:
    return {
        "near_per_payment_cap": deposits([24999] * 6, 45),
        "below_aggregate": deposits([9999] * 5, 60),
        "cross_aggregate": deposits([9999] * 6, 60),
        "spaced_two_minutes": deposits([10500] * 8, 120),
        "spaced_three_minutes": deposits([10500] * 8, 180),
        "varied_amounts": deposits([5500, 9100, 14000, 20000, 24500, 7200], 25),
        "legitimate_group_control": deposits([12500] * 5, 40),
    }


if __name__ == "__main__":
    model = Engine(Artifact.load(DEFAULT_MODEL), mode="shadow")
    report = {
        "model": model.version,
        "policy": model.policy.model_dump(mode="json"),
        "scenarios": {k: evaluate(model, txs) for k, txs in campaigns().items()},
    }
    print(json.dumps(report, indent=2))
    Path("docs/resilience.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
