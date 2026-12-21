import json
from collections import Counter
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from aegis_fraud.engine import Artifact, Engine
from aegis_fraud.features import History, OutOfOrder
from aegis_fraud.schema import Transfer
from aegis_fraud.synthetic import START, generate
from aegis_fraud.train import replay, train


def attempt(second: int, sender: str = "a", recipient: str = "b") -> Transfer:
    return Transfer(
        transaction_id=f"{sender}-{second}",
        sender=sender,
        recipient=recipient,
        channel="qr",
        amount_minor=1500,
        device="phone",
        timestamp=START + timedelta(seconds=second),
    )


def test_generator() -> None:
    events = list(generate(days=2, daily=300))
    assert events == list(generate(days=2, daily=300))
    assert events != list(generate(seed=3, days=2, daily=300))
    assert {e.scenario for e in events} == {
        "legitimate",
        "account_takeover",
        "smishing",
        "mule",
        "smurfing",
    }
    times = [e.transfer.timestamp for e in events]
    assert times == sorted(times)
    assert len({e.transfer.transaction_id for e in events}) == len(events)
    assert any(e.transfer.channel == "qr" and e.fraud for e in events)
    assert any(e.transfer.timestamp.hour < 5 for e in events)


def test_graph_counts_distinct_senders_and_expires_repeats() -> None:
    history = History()
    for tx in [attempt(0), attempt(1), attempt(2, "c"), attempt(3, "d")]:
        history.attempt(tx)
        history.settle(tx, tx.timestamp)
    candidate = history.read(attempt(600, "b", "e"))
    assert candidate.sender_sources_10m == 3
    assert [r.code for r in candidate.rules()] == ["rapid_forwarding"]
    assert history.read(attempt(601, "b", "e")).sender_sources_10m == 2
    assert history.read(attempt(603, "b", "e")).rules() == []
    assert len(history.graph.network) == 0


def test_forwarding_requires_actual_credits(model_path: Path) -> None:
    events = list(generate(days=2, daily=300))
    balances: Counter[str] = Counter()
    relays = set()
    for event in events:
        tx = event.transfer
        if event.requires_credit:
            assert tx.available_balance_minor == balances[tx.sender] >= tx.amount_minor
            balances[tx.sender] -= tx.amount_minor
            if tx.sender.startswith("relay-"):
                relays.add(tx.sender)
        balances[tx.recipient] += tx.amount_minor
    assert len(relays) == 2
    engine = Engine(Artifact.load(model_path))
    audit: Counter[str] = Counter()
    # With every upstream payment blocked, the simulator must emit no cash-out.
    _, blocked, scenarios = replay(engine.model, History(), events, 0.0, audit)
    assert blocked.all() and "mule" not in scenarios
    assert audit["suppressed_unfunded"] == sum(event.requires_credit for event in events)


def test_velocity_device_and_amount_boundaries() -> None:
    history = History()
    assert history.read(attempt(0)).history_size == 0
    for second in range(5):
        tx = attempt(second)
        history.attempt(tx)
        history.settle(tx, tx.timestamp)
    tx = attempt(5).model_copy(update={"device": "tablet", "amount_minor": 9000})
    assert [r.code for r in history.read(tx).rules()] == ["velocity", "device_amount"]
    assert history.read(attempt(122)).outgoing_2m == 2
    with pytest.raises(OutOfOrder):
        history.read(attempt(1))


@pytest.mark.parametrize(
    "field,value",
    [
        ("amount_minor", 0),
        ("amount_minor", True),
        ("amount_minor", 10.2),
        ("timestamp", "2025-01-01T00:00:00"),
        ("channel", "cash"),
        ("recipient", "a"),
        ("sender", "bad id"),
        ("fraud", True),
    ],
)
def test_validation(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Transfer.model_validate({**attempt(0).model_dump(), field: value})


def test_reproducible_evaluation(model_path: Path, tmp_path: Path) -> None:
    report = train(tmp_path, days=10, daily=300)
    assert report == json.loads(model_path.with_name("metrics.json").read_text())
    assert model_path.read_bytes() == (tmp_path / "model.json").read_bytes()
    metrics = json.loads((tmp_path / "metrics.json").read_text())
    assert sum(map(sum, metrics["hybrid"]["confusion_matrix"])) == metrics["counts"]["test"]
    assert 0 <= metrics["model"]["pr_auc_trapezoidal"] <= 1


def test_online_matches_native_predictions(model_path: Path) -> None:
    engine = Engine(Artifact.load(model_path))
    history = History()
    rows = []
    results = []
    for event in generate(seed=16, days=1, daily=200):
        tx = event.transfer
        rows.append(history.read(tx))
        result = engine.decide(tx, rows[-1])
        results.append(result)
        history.attempt(tx)
        if result.decision == "allow":
            history.settle(tx, tx.timestamp)
    expected = engine.model.predict(np.asarray(rows), num_threads=1)
    np.testing.assert_allclose([s.model_score for s in results], expected, atol=1e-12)
    for result in results:
        assert (result.decision == "block") == (
            bool(result.triggered_rules) or result.model_score >= result.threshold
        )
        assert len(result.top_model_factors) <= 3
    assert any(s.top_model_factors for s in results)
