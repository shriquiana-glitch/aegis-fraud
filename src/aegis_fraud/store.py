"""SQLite is the source of truth. Each worker projects the same committed event log."""

import asyncio
import json
import sqlite3
from collections import deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .cases import reconstruct
from .engine import Engine
from .features import Features, History, OutOfOrder
from .schema import CaseReport, Score, Settlement, Transfer


class Conflict(ValueError):
    pass


class UnknownTransfer(LookupError):
    pass


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA wal_autocheckpoint=4096;
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    txid TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('score','settle')),
    transfer TEXT NOT NULL,
    result TEXT NOT NULL,
    UNIQUE(txid,kind)
);
CREATE TABLE IF NOT EXISTS balances (
    account TEXT PRIMARY KEY,
    net_minor INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS settlement_seq ON events(seq) WHERE kind='settle';
CREATE TABLE IF NOT EXISTS models(version TEXT PRIMARY KEY, artifact TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS evidence(seq INTEGER PRIMARY KEY, features TEXT NOT NULL);
"""


class Ledger:
    """Use on a single thread. BEGIN IMMEDIATE also serializes independent processes."""

    def __init__(self, path: Path, engine: Engine) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.engine = engine
        self.history = History()
        self.cursor = 0
        try:
            self.db.executescript(SCHEMA)
            self.db.execute(
                "INSERT OR IGNORE INTO models VALUES (?,?)",
                (engine.version, engine.artifact.model_dump_json()),
            )
            self._sync()
        except BaseException:
            self.db.close()
            raise

    def _sync(self) -> None:
        for seq, kind, payload, result in self.db.execute(
            "SELECT seq,kind,transfer,result FROM events WHERE seq > ? ORDER BY seq",
            (self.cursor,),
        ):
            tx = Transfer.model_validate_json(payload)
            if kind == "score":
                self.history.attempt(tx)
            else:
                self.history.settle(tx, Settlement.model_validate_json(result).settled_at)
            self.cursor = seq

    @contextmanager
    def _transaction(self) -> Iterator[None]:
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
            self.history = History()
            self.cursor = 0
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
        pending: dict[str, tuple[Transfer, int]] = {}
        items: list[tuple[Transfer, Features]] = []
        results: list[int | Score | Conflict | OutOfOrder] = []
        with self._transaction():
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
                    self.history.attempt(tx)
                    pending[tx.transaction_id] = (tx, len(items))
                    results.append(len(items))
                    items.append((tx, row))
                except (Conflict, OutOfOrder) as exc:
                    results.append(exc)
            decisions = self.engine.batch(items)
            if items:
                # One SQL statement per table. SQLite assigns consecutive rowids
                # inside our exclusive writer transaction on this append-only journal.
                event_values = ",".join(["(?,'score',?,?)"] * len(items))
                evidence_values = ",".join(["(?,?)"] * len(items))
                args: list[str] = []
                for (tx, _), decision in zip(items, decisions, strict=True):
                    args.extend(
                        [tx.transaction_id, tx.model_dump_json(), decision.model_dump_json()]
                    )
                insert = self.db.execute(
                    "INSERT INTO events(txid,kind,transfer,result) VALUES " + event_values, args
                )
                assert insert.lastrowid is not None
                if insert.lastrowid != self.cursor + len(items):
                    raise sqlite3.DatabaseError("Unexpected event sequence")
                self.db.execute(
                    "INSERT INTO evidence VALUES " + evidence_values,
                    [
                        value
                        for i, (_, row) in enumerate(items, 1)
                        for value in (self.cursor + i, json.dumps(row))
                    ],
                )
                self.cursor = insert.lastrowid
        return [decisions[r] if isinstance(r, int) else r for r in results]

    def settle(self, event: Settlement) -> Settlement:
        with self._transaction():
            txid = event.transaction_id
            existing = self._find(txid, "settle")
            if existing:
                if Settlement.model_validate_json(existing[1]) != event:
                    raise Conflict("Settlement timestamp already recorded")
                return event
            original = self._find(txid, "score")
            if not original:
                raise UnknownTransfer("Score the transfer before settlement")
            if Score.model_validate_json(original[1]).decision != "allow":
                raise Conflict("A blocked transfer cannot settle")
            self.history.check_time(event.settled_at)
            tx = Transfer.model_validate_json(original[0])
            insert = self.db.execute(
                "INSERT INTO events(txid,kind,transfer,result) VALUES (?,'settle',?,?)",
                (txid, original[0], event.model_dump_json()),
            )
            self.db.executemany(
                """INSERT INTO balances(account,net_minor) VALUES (?,?)
                   ON CONFLICT(account) DO UPDATE SET net_minor=net_minor+excluded.net_minor""",
                [(tx.sender, -tx.amount_minor), (tx.recipient, tx.amount_minor)],
            )
            assert insert.lastrowid is not None
            self.history.settle(tx, event.settled_at)
            self.cursor = insert.lastrowid
            return event


class AsyncLedger:
    """Run each complete transaction on the connection's dedicated worker thread."""

    def __init__(self, ledger: Ledger, worker: ThreadPoolExecutor) -> None:
        self.ledger = ledger
        self.worker = worker
        self.pending: deque[tuple[Transfer, asyncio.Future[Score]]] = deque()
        self.draining: asyncio.Task[None] | None = None

    @classmethod
    async def open(cls, path: Path, engine: Engine) -> "AsyncLedger":
        worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ledger")
        try:
            ledger = await asyncio.get_running_loop().run_in_executor(worker, Ledger, path, engine)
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
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, reconstruct, self.ledger.db, self.ledger.engine, txid
        )

    async def close(self) -> None:
        if self.draining:
            await self.draining
        await asyncio.get_running_loop().run_in_executor(self.worker, self.ledger.db.close)
        self.worker.shutdown()
