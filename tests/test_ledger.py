import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from aegis_fraud.engine import Artifact, Engine
from aegis_fraud.features import OutOfOrder
from aegis_fraud.schema import Settlement, Transfer
from aegis_fraud.security import Tokens
from aegis_fraud.store import Conflict, Ledger
from aegis_fraud.synthetic import START

TOKENS = Tokens(b"test-only-salt-32-characters-00001")


def transfer(txid: str, source: str, target: str, minute: int) -> Transfer:
    return Transfer(
        transaction_id=txid,
        sender=source,
        recipient=target,
        timestamp=START + timedelta(hours=10, minutes=minute),
        channel="qr",
        device="phone",
        amount_minor=1500,
    )


def confirm(tx: Transfer) -> Settlement:
    return Settlement(transaction_id=tx.transaction_id, settled_at=tx.timestamp)


def test_shadow_alert_atomicity_and_mode_isolation(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "observer.db"
    artifact = Artifact.load(model_path)
    ledger = Ledger(path, Engine(artifact, "shadow"), TOKENS)
    tx = transfer("probe", "alice", "bob", 0)
    try:
        ledger.engine.policy = ledger.engine.policy.model_copy(update={"challenge_threshold": 0})
        # Persist this test fixture so replay after rollback reloads the same policy.
        ledger.db.execute(
            "UPDATE policy_audit SET policy=?", (ledger.engine.policy.model_dump_json(),)
        )
        ledger.db.execute("""
            CREATE TRIGGER fail_score BEFORE INSERT ON events
            BEGIN SELECT RAISE(ABORT,'score failed'); END
        """)
        with pytest.raises(sqlite3.IntegrityError):
            ledger.score(tx)
        assert ledger.alerts(0, 100) == []
        ledger.db.execute("DROP TRIGGER fail_score")
        assert ledger.score(tx).recommendation == "challenge"
        assert len(ledger.alerts(0, 100)) == 1
    finally:
        ledger.db.close()
    with pytest.raises(RuntimeError, match="AEGIS_MODE"):
        Ledger(path, Engine(artifact), TOKENS)


def test_rollback_and_restart_with_new_model(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite3"
    artifact = Artifact.load(model_path)
    ledger = Ledger(path, Engine(artifact), TOKENS)
    tx = transfer("one", "alice", "bob", 0)
    try:
        features = ledger.history.read(tx)
        first = ledger.score(tx)
        assert first.decision == "allow"
        assert not first.top_model_factors
        expected = ledger.engine.explain(features)
        ledger.db.execute("""
            CREATE TRIGGER abort_credit BEFORE INSERT ON balances
            WHEN NEW.net_minor > 0 BEGIN SELECT RAISE(ABORT,'credit failed'); END
        """)
        with pytest.raises(sqlite3.IntegrityError):
            ledger.settle(confirm(tx))
        assert ledger.db.execute("SELECT count(*) FROM balances").fetchone() == (0,)
        assert ledger.db.execute("SELECT count(*) FROM events").fetchone() == (1,)
        ledger.db.execute("DROP TRIGGER abort_credit")
        ledger.settle(confirm(tx))
    finally:
        ledger.db.close()

    replacement = artifact.model_copy(update={"threshold": 0.00001})
    restarted = Ledger(path, Engine(replacement), TOKENS)
    try:
        assert restarted.engine.version != first.model_version
        case = restarted.case("one")
        assert case and case.score.model_version == first.model_version
        assert case.score.top_model_factors == expected
        assert not case.graph.settlements
        assert restarted.score(tx) == first
        assert restarted.settle(confirm(tx)) == confirm(tx)
        assert restarted.history.graph.network.number_of_edges() == 1
        assert restarted.history.read(TOKENS.transfer(tx)).outgoing_2m == 1
        assert dict(restarted.db.execute("SELECT * FROM balances")) == {
            TOKENS.digest("account", "alice"): -1500,
            TOKENS.digest("account", "bob"): 1500,
        }
    finally:
        restarted.db.close()


def test_group_conflict_and_rollback(model_path: Path, tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "group.db", Engine(Artifact.load(model_path)), TOKENS)
    tx = transfer("one", "a", "b", 1)
    second = transfer("two", "a", "c", 2)
    try:
        ledger.db.execute("""CREATE TRIGGER abort_batch BEFORE INSERT ON events
              WHEN NEW.seq=2 BEGIN SELECT RAISE(ABORT,'failed'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            ledger.score_batch([tx, second])
        assert ledger.db.execute("SELECT count(*) FROM events").fetchone() == (0,)
        assert ledger.db.execute("SELECT count(*) FROM evidence").fetchone() == (0,)
        ledger.db.execute("DROP TRIGGER abort_batch")
        first, retry, conflict, late, ok = ledger.score_batch(
            [tx, tx, transfer("one", "a", "c", 1), transfer("late", "a", "b", 0), second]
        )
        assert first == retry and ok == ledger.score(second)
        assert isinstance(conflict, Conflict) and isinstance(late, OutOfOrder)
        assert ledger.history.read(TOKENS.transfer(second)).outgoing_2m == 2
    finally:
        ledger.db.close()


def test_salt_mismatch_and_legacy_journal_fail_closed(model_path: Path, tmp_path: Path) -> None:
    engine = Engine(Artifact.load(model_path))
    path = tmp_path / "identity.db"
    ledger = Ledger(path, engine, TOKENS)
    ledger.score(transfer("test", "member", "store", 0))
    ledger.db.close()
    with pytest.raises(RuntimeError, match="SALT"):
        Ledger(path, engine, Tokens(b"x" * 32))
    db = sqlite3.connect(path)
    try:
        db.execute("DROP TABLE ledger_identity")
        db.commit()
    finally:
        db.close()
    with pytest.raises(RuntimeError, match="Legacy"):
        Ledger(path, engine, TOKENS)


def test_blocked_and_pending_never_form_chains(model_path: Path, tmp_path: Path) -> None:
    engine = Engine(Artifact.load(model_path).model_copy(update={"threshold": 1.0}))
    ledger = Ledger(tmp_path / "flows.sqlite3", engine, TOKENS)
    try:
        first = transfer("one", "victim", "a", 0)
        second = transfer("two", "a", "b", 1)
        ledger.score(first)
        ledger.settle(confirm(first))
        ledger.score(second)
        with pytest.raises(OutOfOrder):
            ledger.settle(Settlement(transaction_id="two", settled_at=first.timestamp))
        pending = ledger.score(transfer("pending", "b", "sink", 2))
        assert pending.decision == "allow"
        ledger.settle(
            Settlement(transaction_id="two", settled_at=START + timedelta(hours=10, minutes=3))
        )
        last = transfer("last", "b", "sink", 4)
        blocked = ledger.score(last)
        assert [rule.code for rule in blocked.triggered_rules] == ["multi_hop"]
        with pytest.raises(Conflict):
            ledger.settle(confirm(last))
        assert ledger.history.graph.network.number_of_edges() == 2
        assert TOKENS.digest("account", "sink") not in ledger.history.graph.network
        assert ledger.score(last) == blocked
    finally:
        ledger.db.close()


@pytest.mark.parametrize(
    "bad",
    [
        {"available_balance_minor": 0},
        {"available_balance_minor": True},
        {"recipient_created_at": "2026-03-01T00:00:00Z"},
        {"recipient_created_at": "2023-03-01T00:00:00"},
    ],
)
def test_context_validation(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Transfer.model_validate({**transfer("one", "alice", "bob", 0).model_dump(), **bad})
