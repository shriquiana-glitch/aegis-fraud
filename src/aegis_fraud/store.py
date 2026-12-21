"""SQLite is the source of truth. Each worker projects the same committed event log."""

import asyncio
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .engine import Engine
from .features import History, OutOfOrder
from .schema import Score, Settlement, Transfer


class Conflict(ValueError):
    pass


class UnknownTransfer(LookupError):
    pass


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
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
        with self._transaction():
            previous = self._find(tx.transaction_id, "score")
            if previous:
                if Transfer.model_validate_json(previous[0]) != tx:
                    raise Conflict("Transaction ID already used with different fields")
                return Score.model_validate_json(previous[1])
            decision = self.engine.decide(tx, self.history.read(tx))
            self.db.execute(
                "INSERT INTO events(txid,kind,transfer,result) VALUES (?,'score',?,?)",
                (tx.transaction_id, tx.model_dump_json(), decision.model_dump_json()),
            )
            return decision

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
            self.db.execute(
                "INSERT INTO events(txid,kind,transfer,result) VALUES (?,'settle',?,?)",
                (txid, original[0], event.model_dump_json()),
            )
            self.db.executemany(
                """INSERT INTO balances(account,net_minor) VALUES (?,?)
                   ON CONFLICT(account) DO UPDATE SET net_minor=net_minor+excluded.net_minor""",
                [(tx.sender, -tx.amount_minor), (tx.recipient, tx.amount_minor)],
            )
            return event


class AsyncLedger:
    """Run each complete transaction on the connection's dedicated worker thread."""

    def __init__(self, ledger: Ledger, worker: ThreadPoolExecutor) -> None:
        self.ledger = ledger
        self.worker = worker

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
        return await asyncio.get_running_loop().run_in_executor(self.worker, self.ledger.score, tx)

    async def settle(self, event: Settlement) -> Settlement:
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, self.ledger.settle, event
        )

    async def close(self) -> None:
        await asyncio.get_running_loop().run_in_executor(self.worker, self.ledger.db.close)
        self.worker.shutdown()
