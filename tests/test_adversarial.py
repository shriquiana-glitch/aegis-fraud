"""Adaptive attempts, time and amount boundaries, and counterexamples."""

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from aegis_fraud.bolivia import assess
from aegis_fraud.engine import Artifact, Engine
from aegis_fraud.features import History
from aegis_fraud.schema import LocalRisk, Policy, Transfer
from aegis_fraud.synthetic import START
from benchmarks.resilience import campaigns, deposits, evaluate

POLICY = Policy.initial(0.45)


def inspect(tx: Transfer, history: History | None = None, policy: Policy = POLICY) -> LocalRisk:
    h = history or History()
    return assess(tx, h.read(tx), policy, h)


@pytest.mark.parametrize(
    "name,expected",
    [
        ("near_per_payment_cap", 2),
        ("below_aggregate", 0),
        ("cross_aggregate", 1),
        ("spaced_two_minutes", 4),
        ("spaced_three_minutes", 0),
        ("varied_amounts", 0),
        ("legitimate_group_control", 1),
    ],
)
def test_adaptive_deposits(model_path: Path, name: str, expected: int) -> None:
    outcome = evaluate(Engine(Artifact.load(model_path), mode="shadow"), campaigns()[name])
    assert outcome["smurfing_matches"] == expected
    assert outcome["block"] >= expected
    assert outcome["block"] + outcome["challenge"] + outcome["allow"] == outcome["attempts"]


def test_open_lower_time_boundary_and_cents() -> None:
    h = History()
    for tx in deposits([10000] * 4, 1):
        h.attempt(tx)
        h.settle(tx, tx.timestamp)
    candidate = deposits([10000] * 5, 1)[-1]
    almost = candidate.model_copy(update={"amount_minor": 9999})
    assert not h.read(almost).rules()
    assert h.read(candidate).rules()[0].code == "smurfing"
    exact = candidate.model_copy(update={"timestamp": START + timedelta(hours=12, minutes=10)})
    assert not h.read(exact).rules()


def test_nonsettled_probes_device_isolation_and_timeout() -> None:
    h = History()
    a, b, c = deposits([5000, 20000, 180000], 120)
    h.attempt(a)
    h.attempt(b.model_copy(update={"sender": a.sender, "device": a.device}))
    last = c.model_copy(update={"sender": a.sender, "device": a.device})
    assert not h.graph.network
    assert [s.code for s in inspect(last, h).signals] == ["threshold_probing"]
    assert not inspect(c, h).signals
    assert not inspect(last.model_copy(update={"device": "other"}), h).signals
    assert not inspect(last.model_copy(update={"sender": "other"}), h).signals
    assert not inspect(
        last.model_copy(update={"timestamp": a.timestamp + timedelta(seconds=600)}), h
    ).signals
    assert not inspect(last, h, Policy(block_threshold=0.45, probing_window_seconds=120)).signals


@pytest.mark.parametrize(
    "instant,expected",
    [
        ("2026-01-17T01:59:00Z", False),  # Friday 21:59 in Bolivia
        ("2026-01-17T02:00:00Z", True),
        ("2026-01-18T17:00:00Z", True),
        ("2026-01-19T09:59:00Z", True),
        ("2026-01-19T10:00:00Z", False),
    ],
)
def test_qr_baiting_uses_bolivian_clock(instant: str, expected: bool) -> None:
    at = datetime.fromisoformat(instant)
    tx = deposits([90000], 0)[0].model_copy(
        update={
            "daily_limit_minor": 100000,
            "timestamp": at,
            "recipient_created_at": at - timedelta(days=2),
        }
    )
    assert ("qr_baiting" in {s.code for s in inspect(tx).signals}) == expected
    for change in (
        {"amount_minor": 89999},
        {"channel": "bank"},
        {"daily_limit_minor": None},
        {"recipient_created_at": at - timedelta(days=7)},
    ):
        assert not inspect(tx.model_copy(update=change)).signals


def test_calendar_leap_year_and_no_standalone_alert() -> None:
    policy = Policy.model_validate({"block_threshold": 0.45, "bonus_dates": ["2028-02-27"]})
    at = datetime.fromisoformat("2028-02-28T02:00:00Z")
    tx = deposits([40000], 0)[0].model_copy(update={"timestamp": at})
    assert policy.bonus_dates == (date(2028, 2, 27),)
    risk = inspect(tx, policy=policy)
    assert risk.calendar == ["fin_de_mes", "bono"] and not risk.signals
    payday = tx.model_copy(
        update={
            "timestamp": datetime.fromisoformat("2026-12-15T15:00:00-04:00"),
            "recipient_created_at": datetime.fromisoformat("2026-12-14T07:00:00-04:00"),
            "available_balance_minor": 50000,
        }
    )
    signals = inspect(payday)
    assert signals.calendar == ["quincena", "aguinaldo"]
    assert [r.code for r in signals.signals] == ["payday_drain"]
