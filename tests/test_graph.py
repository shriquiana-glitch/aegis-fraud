from datetime import timedelta

import pytest

from aegis_fraud.features import History
from aegis_fraud.schema import Policy, Transfer
from aegis_fraud.synthetic import START


def payment(at: int, sender: str, recipient: str, amount: int = 1000) -> Transfer:
    return Transfer(
        transaction_id=f"tx{at}",
        sender=sender,
        recipient=recipient,
        amount_minor=amount,
        device="usual",
        timestamp=START + timedelta(seconds=at),
        channel="qr",
    )


def record(h: History, *payments: Transfer) -> None:
    for tx in payments:
        h.attempt(tx)
        h.settle(tx, tx.timestamp)


def test_chain_requires_temporal_order_distinct_nodes_and_amounts() -> None:
    h = History()
    record(h, payment(0, "victim", "a"), payment(30, "a", "b", 800))
    row = h.read(payment(50, "b", "cash", 650))
    assert [rule.code for rule in row.rules()] == ["multi_hop"]
    assert not h.read(payment(51, "b", "victim")).chain
    assert not h.read(payment(52, "b", "cash", 50)).chain
    assert not h.read(payment(600, "b", "cash")).chain
    h = History()
    record(h, payment(0, "a", "b"), payment(30, "victim", "a"))
    assert not h.read(payment(60, "b", "cash")).chain


def test_fan_out_counts_unique_destinations_after_receipt() -> None:
    h = History()
    record(
        h,
        payment(0, "m", "old"),
        payment(1, "source", "m"),
        payment(2, "m", "p"),
        payment(3, "m", "p"),
    )
    assert h.read(payment(4, "m", "q")).fan_out == 2
    record(h, payment(4, "m", "q"))
    row = h.read(payment(5, "m", "r"))
    assert "fan_out" in {factor.code for factor in row.rules()}


def test_attempts_do_not_create_money_or_credit_history() -> None:
    h = History()
    for i in range(5):
        h.attempt(payment(i, f"user{i}", "m"))
    tx = payment(6, "m", "cash")
    assert not h.read(tx).rules()
    assert not h.graph.network
    assert h.read(payment(7, "user0", "m")).first_payment
    assert h.read(payment(8, "user0", "m")).payee_attempts == 5


def test_profile_retains_paid_pairs_and_measures_drain() -> None:
    h = History()
    record(h, payment(0, "a", "old"))
    for day in range(1, 32):
        record(h, payment(day * 86400, "a", "usual"))
    t = 32 * 86400 + 12 * 3600
    assert not h.read(payment(t, "a", "old")).first_payment
    assert h.read(payment(t, "a", "usual", 600)).unusual_hour
    record(h, payment(t, "a", "usual", 600))
    tx = payment(t + 10, "a", "new", 300).model_copy(
        update={
            "recipient_created_at": START + timedelta(days=32),
            "available_balance_minor": 400,
        }
    )
    row = h.read(tx)
    assert row.first_payment and row.young_payee and not row.unusual_hour
    assert row.drain_10m == pytest.approx(0.9)
    assert row.amount_ratio == pytest.approx(0.3)
    assert not row.unfamiliar_device
    assert h.read(payment(t + 600, "a", "new")).drain_10m == -1


def test_smurfing_requires_small_settled_credits_from_distinct_sources() -> None:
    h = History()
    for i in range(5):
        h.attempt(payment(i, f"blocked{i}", "pool", 12000))
    assert h.read(payment(6, "last", "pool", 12000)).split_sources == 1
    for i in range(4):
        record(h, payment(10 + i, f"s{i}", "pool", 12000 + i * 100))
    record(h, payment(14, "s0", "pool", 12000))
    assert not h.read(payment(15, "s0", "pool", 12000)).rules()
    assert not h.read(payment(16, "last", "pool", 30000)).rules()
    tx = payment(17, "last", "pool", 12000)
    result = h.read(tx)
    assert result.split_sources == 5
    assert result.split_total_bob == 726
    assert [f.code for f in result.rules()] == ["smurfing"]
    assert not h.read(payment(615, "last", "pool", 12000)).rules()


def test_live_limits_preserve_model_features() -> None:
    h = History()
    for i in range(3):
        record(h, payment(i, f"payer{i}", "collector", 30000))
    tx = payment(40, "payer3", "collector", 30000)
    row = h.read(tx)
    assert row.split_sources == 0 and not row.rules()
    policy = Policy.model_validate(
        {
            "block_threshold": 0.5,
            "smurfing_max_bob": "300.00",
            "smurfing_min_senders": 4,
            "smurfing_total_bob": "1200.00",
        }
    )
    assert [r.code for r in h.policy_rules(tx, row, policy)] == ["smurfing"]
    assert row == h.read(tx)
    assert row.challenges(0.35, policy)[0].code == "medium_risk"
    assert not row.challenges(0.34999, policy)
