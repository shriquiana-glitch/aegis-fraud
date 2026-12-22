"""The SQL ledger is the source of truth. Each worker projects the same committed event log."""

import asyncio
import json
import logging
import sqlite3
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Protocol

from . import audit
from .bolivia import assess
from .database import ConnectionType
from .engine import Engine
from .features import LOCAL, Features, History, OutOfOrder
from .operations import TABLES as OPERATIONS_TABLES
from .operations import Conflict as Conflict
from .operations import Operations
from .operations import UnknownTransfer as UnknownTransfer
from .schema import (
    CaseReport,
    PolicyUpdate,
    PolicyVersion,
    Score,
    Settlement,
    ShadowAlert,
    Transfer,
)
from .security import Tokens

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA wal_autocheckpoint=4096;
"""
TABLES = (
    """
CREATE TABLE IF NOT EXISTS events (
    seq BIGINT PRIMARY KEY,
    txid TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('score','settle')),
    transfer TEXT NOT NULL,
    result TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    UNIQUE(txid,kind)
);
CREATE TABLE IF NOT EXISTS balances (
    account TEXT PRIMARY KEY,
    net_minor BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS settlement_seq ON events(seq) WHERE kind='settle';
CREATE TABLE IF NOT EXISTS models(version TEXT PRIMARY KEY, artifact TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS evidence(seq BIGINT PRIMARY KEY, features TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger_identity(id INTEGER PRIMARY KEY, marker TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS policy_audit(
    version BIGINT PRIMARY KEY, actor TEXT NOT NULL, reason TEXT NOT NULL,
    changed_at TEXT NOT NULL, policy TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attestations(reference TEXT PRIMARY KEY,txid TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS shadow_alerts(seq BIGINT PRIMARY KEY, alert TEXT NOT NULL);
"""
    + audit.HEAD_TABLE
    + OPERATIONS_TABLES
)


class Journal[DB: ConnectionType]:
    """Mutations run under BEGIN IMMEDIATE or a transaction-scoped PostgreSQL lock."""

    def __init__(self, db: DB, engine: Engine, tokens: Tokens) -> None:
        self.db = db
        self.engine = engine
        self.tokens = tokens
        self.invalidate()

    def invalidate(self) -> None:
        self.history = History()
        self.tip = audit.Head()

    def initialize(self) -> None:
        # Phase 5 ledgers can continue enforcing. Never mix enforcement and observation.
        purpose = "aegis-shadow-v6" if self.engine.mode == "shadow" else "aegis-v5"
        legacy = self.tokens.digest("ledger", purpose)
        marker = self.tokens.digest("ledger", "chained-v1-" + purpose)
        saved = self.db.execute("SELECT marker FROM ledger_identity WHERE id=1").fetchone()
        if saved is None:
            if (
                self.db.execute("SELECT 1 FROM events LIMIT 1").fetchone()
                or self.db.execute("SELECT 1 FROM balances LIMIT 1").fetchone()
            ):
                raise RuntimeError("Legacy ledger detected. Use a new DB or migrate offline.")
            self.db.execute("INSERT INTO ledger_identity VALUES (1,?)", (marker,))
            self._audit(self.engine.policy, "system", "initial")
            audit.Head().save(self.db, self.tokens)
        elif saved[0] == legacy:
            audit.migrate(self.db, self.tokens)
            self.db.execute("UPDATE ledger_identity SET marker=? WHERE id=1", (marker,))
        elif saved[0] != marker:
            raise RuntimeError("AEGIS_HASH_SALT or AEGIS_MODE does not match this ledger")
        self.db.execute(
            "INSERT INTO models VALUES (?,?) ON CONFLICT(version) DO NOTHING",
            (self.engine.version, self.engine.artifact.model_dump_json()),
        )
        try:
            self._sync()
        except audit.IntegrityError as exc:
            # Keep read-only verification available even if startup replay fails.
            logging.getLogger(__name__).error(
                "journal_replay_failed reason=%s seq=%s", exc.reason, exc.seq
            )
            self.invalidate()

    def _audit(self, policy: PolicyVersion, user: str, reason: str) -> None:
        self.db.execute(
            "INSERT INTO policy_audit VALUES (?,?,?,?,?)",
            (
                policy.version,
                self.tokens.digest("operator", user),
                reason,
                datetime.now(LOCAL).isoformat(),
                policy.model_dump_json(),
            ),
        )

    def policy(self, change: PolicyUpdate | None = None) -> PolicyVersion:
        with self._transaction():
            current = self.engine.policy
            if change is None:
                return current
            if change.expected_version != current.version:
                raise Conflict("Policy version changed. Read current settings.")
            new = PolicyVersion(
                **change.model_dump(exclude={"user", "reason", "expected_version"}),
                version=current.version + 1,
            )
            self._audit(new, change.user, change.reason)
            self.engine.policy = new
            return new

    def case(self, txid: str) -> CaseReport | None:
        return self.operation(lambda op: op.verified_case(txid))

    def alerts(self, after: int, limit: int) -> list[ShadowAlert]:
        return [
            ShadowAlert.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT alert FROM shadow_alerts WHERE seq>? ORDER BY seq LIMIT ?", (after, limit)
            )
        ]

    def _sync(self) -> None:
        current = self.db.execute(
            "SELECT policy FROM policy_audit ORDER BY version DESC LIMIT 1"
        ).fetchone()
        assert current
        self.engine.policy = PolicyVersion.model_validate_json(current[0])
        head = audit.read_head(self.db, self.tokens)
        if not self.tip.seq:
            audit.check_start(self.db)
        if head.seq < self.tip.seq:
            raise audit.IntegrityError("rollback")
        for event in audit.events(self.db, self.tip.seq):
            self.tip = event.check(self.tip)
            tx = Transfer.model_validate_json(event.transfer)
            if event.kind == "score":
                self.history.attempt(tx)
            else:
                self.history.settle(tx, Settlement.model_validate_json(event.result).settled_at)
        if head.seq != self.tip.seq or head.record_hash != self.tip.record_hash:
            raise audit.IntegrityError("checkpoint_mismatch")
        self.tip = head
        if head.seq:
            tail = self.db.execute(audit.SELECT_EVENT + "WHERE e.seq=?", (head.seq,)).fetchone()
            if (
                not tail
                or audit.Event(*tail).digest() != head.record_hash
                or tail[7] != head.record_hash
            ):
                raise audit.IntegrityError("tail_mismatch", head.seq)

    def _link(
        self, txid: str, kind: str, payload: str, result: str, features: str | None
    ) -> tuple[int, str, str]:
        seq = self.tip.seq + 1
        previous = self.tip.record_hash
        digest = audit.Event(seq, txid, kind, payload, result, features, previous, "").digest()
        self.tip = audit.Head(seq, digest, self.tip.migrated_through)
        return seq, previous, digest

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        if not isinstance(self.db, sqlite3.Connection):
            self._sync()
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._sync()
            yield
            self.db.commit()
        except (Conflict, UnknownTransfer, OutOfOrder):
            self.db.rollback()
            raise
        except BaseException:
            self.db.rollback()
            # A failed write after read() could have expired edges prematurely.
            self.invalidate()
            raise

    def _find(self, txid: str, kind: str) -> tuple[str, str] | None:
        row = self.db.execute(
            "SELECT transfer,result FROM events WHERE txid=? AND kind=?", (txid, kind)
        ).fetchone()
        return (str(row[0]), str(row[1])) if row else None

    def score(self, tx: Transfer) -> Score:
        result = self.score_batch([tx])[0]
        if isinstance(result, Exception):
            raise result
        return result

    def score_batch(self, requests: list[Transfer]) -> list[Score | Conflict | OutOfOrder]:
        # The private projection is inaccessible to readers until commit. A failed
        # write discards it and the next transaction replays the committed log.
        with self._transaction():
            return self._score_tokens([self.tokens.transfer(tx) for tx in requests], requests)

    def operation[T](self, fn: Callable[[Operations], T]) -> T:
        with self._transaction():
            return fn(Operations(self.db, self.engine, self.tokens, self._score_tokens))

    def _score_tokens(
        self, requests: list[Transfer], raw: list[Transfer] | None = None
    ) -> list[Score | Conflict | OutOfOrder]:
        """Shared atomic scoring path. Inbox transfers are already pseudonymized."""
        matches = []
        local_risk = []
        pending: dict[str, tuple[Transfer, int]] = {}
        items: list[tuple[Transfer, Features]] = []
        results: list[int | Score | Conflict | OutOfOrder] = []
        keys = [t.transaction_id for t in requests]
        placeholders = ",".join("?" for _ in keys)
        existing = {
            key: (payload, result)
            for key, payload, result in self.db.execute(
                "SELECT txid,transfer,result FROM events WHERE kind='score' "
                f"AND txid IN ({placeholders})",
                keys,
            )
        }
        for tx in requests:
            try:
                local = pending.get(tx.transaction_id)
                if local:
                    if local[0] != tx:
                        raise Conflict("Transaction ID already used with different fields")
                    results.append(local[1])
                    continue
                previous = existing.get(tx.transaction_id)
                if previous:
                    if Transfer.model_validate_json(previous[0]) != tx:
                        raise Conflict("Transaction ID already used with different fields")
                    results.append(Score.model_validate_json(previous[1]))
                    continue
                row = self.history.read(tx)
                local_risk.append(assess(tx, row, self.engine.policy, self.history))
                matches.append(self.history.policy_rules(tx, row, self.engine.policy))
                self.history.attempt(tx)
                pending[tx.transaction_id] = (tx, len(items))
                results.append(len(items))
                items.append((tx, row))
            except (Conflict, OutOfOrder) as exc:
                results.append(exc)
        decisions = self.engine.batch(items, matches, local_risk)
        if items:
            values = ",".join(["(?,?,'score',?,?,?,?)"] * len(items))
            evidence = ",".join(["(?,?)"] * len(items))
            args: list[str | int] = []
            snapshots: list[str | int] = []
            for (tx, row), decision in zip(items, decisions, strict=True):
                raw_tx = tx.model_dump_json()
                raw_score = decision.model_dump_json()
                features = json.dumps(row)
                seq, prev, digest = self._link(
                    tx.transaction_id, "score", raw_tx, raw_score, features
                )
                args.extend([seq, tx.transaction_id, raw_tx, raw_score, prev, digest])
                snapshots.extend([seq, features])
                if decision.mode == "shadow" and decision.recommendation != "allow":
                    alert = ShadowAlert(
                        sequence=seq,
                        transaction_token=tx.transaction_id,
                        timestamp=tx.timestamp,
                        recommendation=decision.recommendation,
                        model_score=decision.model_score,
                        policy_version=decision.policy_version,
                        signals=sorted(
                            {
                                r.code
                                for r in decision.triggered_rules
                                + decision.challenge_reasons
                                + decision.bolivia.signals
                            }
                            | (
                                {"model_threshold"}
                                if decision.model_score >= decision.threshold
                                else set()
                            )
                        ),
                    )
                    self.db.execute(
                        "INSERT INTO shadow_alerts VALUES (?,?)",
                        (self.tip.seq, alert.model_dump_json()),
                    )
            self.db.execute(
                "INSERT INTO events(seq,txid,kind,transfer,result,prev_hash,record_hash) VALUES "
                + values,
                args,
            )
            self.db.execute("INSERT INTO evidence VALUES " + evidence, snapshots)
            self.tip.save(self.db, self.tokens)
        resolved: list[Score | Conflict | OutOfOrder] = []
        for tx, item in zip(raw if raw is not None else requests, results, strict=True):
            value = decisions[item] if isinstance(item, int) else item
            if isinstance(value, Score):
                value = value.model_copy(update={"transaction_id": tx.transaction_id})
            resolved.append(value)
        return resolved

    def settle(self, event: Settlement) -> Settlement:
        original_event = event
        reference = event.step_up_reference
        event = event.model_copy(
            update={
                "transaction_id": self.tokens.digest("transaction", event.transaction_id),
                "step_up_reference": self.tokens.digest("attestation", reference)
                if reference
                else None,
            }
        )
        with self._transaction():
            txid = event.transaction_id
            existing = self._find(txid, "settle")
            if existing:
                if Settlement.model_validate_json(existing[1]) != event:
                    raise Conflict("Settlement timestamp already recorded")
                return original_event
            original = self._find(txid, "score")
            if not original:
                raise UnknownTransfer("Score the transfer before settlement")
            action = Score.model_validate_json(original[1]).decision
            if action == "block":
                raise Conflict("A blocked transfer cannot settle")
            if (action == "challenge") != bool(event.step_up_reference):
                raise Conflict("A challenge requires a verified step-up reference")
            self.history.check_time(event.settled_at)
            if event.step_up_reference:
                if self.db.execute(
                    "SELECT 1 FROM attestations WHERE reference=?", (event.step_up_reference,)
                ).fetchone():
                    raise Conflict("Step-up reference already consumed")
                self.db.execute(
                    "INSERT INTO attestations VALUES (?,?)", (event.step_up_reference, txid)
                )
            tx = Transfer.model_validate_json(original[0])
            result = event.model_dump_json()
            seq, prev, digest = self._link(txid, "settle", original[0], result, None)
            self.db.execute(
                "INSERT INTO events(seq,txid,kind,transfer,result,prev_hash,record_hash) "
                "VALUES (?,?,'settle',?,?,?,?)",
                (seq, txid, original[0], result, prev, digest),
            )
            self.tip.save(self.db, self.tokens)
            self.db.executemany(
                """INSERT INTO balances(account,net_minor) VALUES (?,?)
                   ON CONFLICT(account) DO UPDATE
                   SET net_minor=balances.net_minor+excluded.net_minor""",
                [(tx.sender, -tx.amount_minor), (tx.recipient, tx.amount_minor)],
            )
            self.history.settle(tx, event.settled_at)
            return original_event


class Ledger(Journal[sqlite3.Connection]):
    def __init__(self, path: Path, engine: Engine, tokens: Tokens) -> None:
        self.read_uri = None if str(path) == ":memory:" else path.resolve().as_uri() + "?mode=ro"
        path.parent.mkdir(parents=True, exist_ok=True)
        super().__init__(sqlite3.connect(path, isolation_level=None, timeout=5), engine, tokens)
        try:
            self.db.executescript(
                SCHEMA
                + TABLES.replace(
                    "net_minor BIGINT NOT NULL",
                    "net_minor BIGINT NOT NULL CHECK(typeof(net_minor)='integer')",
                )
            )
            self.db.execute("BEGIN IMMEDIATE")
            self.initialize()
            self.db.commit()
        except BaseException:
            self.db.close()
            raise


class Store(Protocol):
    async def snapshot[T](self, fn: Callable[[Operations], T]) -> T: ...
    async def operation[T](self, fn: Callable[[Operations], T]) -> T: ...
    async def alerts(self, after: int, limit: int) -> list[ShadowAlert]: ...
    async def score(self, tx: Transfer) -> Score: ...
    async def settle(self, event: Settlement) -> Settlement: ...
    async def case(self, txid: str) -> CaseReport | None: ...
    async def policy(self, change: PolicyUpdate | None = None) -> PolicyVersion: ...
    async def close(self) -> None: ...


class AsyncLedger:
    """Run each complete transaction on the connection's dedicated worker thread."""

    def __init__(self, ledger: Ledger, worker: ThreadPoolExecutor) -> None:
        self.ledger = ledger
        self.worker = worker
        self.pending: deque[tuple[Transfer, asyncio.Future[Score]]] = deque()
        self.draining: asyncio.Task[None] | None = None

    @classmethod
    async def open(cls, path: Path, engine: Engine, tokens: Tokens) -> "AsyncLedger":
        worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ledger")
        try:
            ledger = await asyncio.get_running_loop().run_in_executor(
                worker, Ledger, path, engine, tokens
            )
        except BaseException:
            worker.shutdown()
            raise
        return cls(ledger, worker)

    async def score(self, tx: Transfer) -> Score:
        future: asyncio.Future[Score] = asyncio.get_running_loop().create_future()
        self.pending.append((tx, future))
        if self.draining is None or self.draining.done():
            self.draining = asyncio.create_task(self._drain())
        return await future

    async def _drain(self) -> None:
        # Coalesce only ready requests. No timer or acknowledgement before durable commit.
        while self.pending:
            group = [self.pending.popleft() for _ in range(min(len(self.pending), 32))]
            try:
                results = await asyncio.get_running_loop().run_in_executor(
                    self.worker, self.ledger.score_batch, [tx for tx, _ in group]
                )
            except Exception as exc:
                for _, future in group:
                    if not future.done():
                        future.set_exception(exc)
                continue
            for (_, future), result in zip(group, results, strict=True):
                if not future.done():
                    if isinstance(result, Exception):
                        future.set_exception(result)
                    else:
                        future.set_result(result)

    async def settle(self, event: Settlement) -> Settlement:
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, self.ledger.settle, event
        )

    async def case(self, txid: str) -> CaseReport | None:
        return await asyncio.get_running_loop().run_in_executor(self.worker, self.ledger.case, txid)

    async def policy(self, change: PolicyUpdate | None = None) -> PolicyVersion:
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, self.ledger.policy, change
        )

    async def alerts(self, after: int, limit: int) -> list[ShadowAlert]:
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, self.ledger.alerts, after, limit
        )

    async def operation[T](self, fn: Callable[[Operations], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, self.ledger.operation, fn
        )

    async def snapshot[T](self, fn: Callable[[Operations], T]) -> T:
        uri = self.ledger.read_uri
        if uri is None:
            return await self.operation(fn)

        def read() -> T:
            # Keep reporting off the scoring worker and its native LightGBM predictor.
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                connection.execute("BEGIN")
                evaluator = Engine(self.ledger.engine.artifact)
                return fn(Operations(connection, evaluator, self.ledger.tokens))

        return await asyncio.to_thread(read)

    async def close(self) -> None:
        if self.draining:
            await self.draining
        await asyncio.get_running_loop().run_in_executor(self.worker, self.ledger.db.close)
        self.worker.shutdown()
