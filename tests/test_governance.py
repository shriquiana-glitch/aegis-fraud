import sqlite3
from pathlib import Path

import pytest

from aegis_fraud.cases import _prior_settlements
from aegis_fraud.drift import Baseline, Distribution, monitor, psi
from aegis_fraud.engine import Artifact, Engine
from aegis_fraud.operations import Operations
from aegis_fraud.schema import Transfer
from aegis_fraud.security import Tokens
from aegis_fraud.store import Ledger
from aegis_fraud.synthetic import START


def test_settlement_paging_keeps_sequence_cutoff() -> None:
    db = sqlite3.connect(":memory:")
    try:
        db.execute(
            "CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT,transfer TEXT,result TEXT)"
        )
        db.executemany(
            "INSERT INTO events VALUES (?,'settle',?,?)", [(i, str(i), str(i)) for i in range(300)]
        )
        assert [int(tx) for tx, _ in _prior_settlements(db, 257)] == list(range(256, -1, -1))
    finally:
        db.close()


def test_training_partition_only(model_path: Path) -> None:
    import json

    metrics = json.loads(model_path.with_name("metrics.json").read_bytes())
    baseline = Artifact.load(model_path).baseline
    assert baseline is not None
    for distribution in (baseline.amount_bob, baseline.model_score):
        assert sum(distribution.counts) == metrics["counts"]["train"]


def test_drift_boundaries_and_smoothing() -> None:
    assert psi([2, 3], [4, 6]) == 0
    assert psi([50, 50], [80, 20]) == pytest.approx(0.415888308)
    assert psi([0, 1], [1, 0]) > 0.20
    equal = Distribution.fit([1.0] * 50)
    baseline = Baseline(amount_bob=equal, model_score=equal)
    assert monitor("old", None, []).status == "baseline_missing"
    assert monitor("active", baseline, []).status == "no_data"
    assert monitor("active", baseline, [(1, 1)] * 50).status == "stable"
    assert monitor("active", baseline, [(0, 1)] * 50).alerts == ["amount_bob"]


def test_inbox_restart_and_atomic_commit(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "inbox.db"
    artifact = Artifact.load(model_path)
    tokens = Tokens(b"a" * 32)
    ledger = Ledger(path, Engine(artifact), tokens)
    tx = Transfer(
        transaction_id="case",
        sender="a",
        recipient="b",
        device="c",
        amount_minor=5000,
        timestamp=START,
        channel="qr",
    )
    try:
        assert ledger.operation(lambda op: op.enqueue(tx)).status == "pending"
        ledger.db.execute("""CREATE TRIGGER fail_consume BEFORE UPDATE ON inbox
                        BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            ledger.operation(Operations.consume)
        assert ledger.case("case") is None
        ledger.db.execute("DROP TRIGGER fail_consume")
    finally:
        ledger.db.close()
    again = Ledger(path, Engine(artifact), tokens)
    try:
        assert again.operation(Operations.consume)
        assert not again.operation(Operations.consume)
        assert again.case("case") is not None
        assert again.operation(Operations.health).sample_size == 1
    finally:
        again.db.close()
    replaced = Ledger(path, Engine(artifact.model_copy(update={"threshold": 0.12345})), tokens)
    try:
        assert replaced.operation(Operations.health).sample_size == 0
    finally:
        replaced.db.close()
