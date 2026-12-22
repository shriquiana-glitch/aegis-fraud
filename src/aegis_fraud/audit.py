"""Versioned SHA-256 event chain with an authenticated, transactional high-water mark."""

import hmac
import json
from collections.abc import Iterator
from hashlib import sha256
from typing import NamedTuple

from pydantic import BaseModel

from .database import ConnectionType
from .security import Tokens

GENESIS = "0" * 64
PAGE = 512
HEAD_TABLE = """
CREATE TABLE IF NOT EXISTS audit_head (
 id INTEGER PRIMARY KEY CHECK(id=1), seq BIGINT NOT NULL, record_hash TEXT NOT NULL,
 migrated_through BIGINT NOT NULL, seal TEXT NOT NULL
);
"""


class IntegrityError(RuntimeError):
    def __init__(self, reason: str, seq: int | None = None):
        self.reason = reason
        self.seq = seq
        super().__init__(reason)


class Verification(BaseModel):
    valid: bool
    verified_records: int
    head_hash: str | None = None
    first_invalid_seq: int | None = None
    reason: str | None = None
    migrated_through: int = 0


class Head(NamedTuple):
    seq: int = 0
    record_hash: str = GENESIS
    migrated_through: int = 0

    def seal(self, tokens: Tokens) -> str:
        return tokens.digest(
            "audit-head-v1", f"{self.seq}:{self.record_hash}:{self.migrated_through}"
        )

    def save(self, db: ConnectionType, tokens: Tokens) -> None:
        db.execute(
            """INSERT INTO audit_head(id,seq,record_hash,migrated_through,seal)
                    VALUES (1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    seq=excluded.seq,record_hash=excluded.record_hash,
                    migrated_through=excluded.migrated_through,seal=excluded.seal""",
            (*self, self.seal(tokens)),
        )


def read_head(db: ConnectionType, tokens: Tokens) -> Head:
    row = db.execute(
        "SELECT seq,record_hash,migrated_through,seal FROM audit_head WHERE id=1"
    ).fetchone()
    if not row:
        raise IntegrityError("missing_checkpoint")
    tip = Head(row[0], row[1], row[2])
    if not isinstance(row[3], str) or not hmac.compare_digest(
        tip.seal(tokens).encode(), row[3].encode()
    ):
        raise IntegrityError("checkpoint_authentication")
    return tip


class Event(NamedTuple):
    seq: int
    txid: str
    kind: str
    transfer: str
    result: str
    features: str | None
    prev_hash: str
    record_hash: str

    def check(self, previous: Head) -> Head:
        if self.seq != previous.seq + 1:
            raise IntegrityError("sequence_gap", previous.seq + 1)
        if self.prev_hash != previous.record_hash:
            raise IntegrityError("previous_hash", self.seq)
        if self.record_hash != self.digest():
            raise IntegrityError("record_hash", self.seq)
        return Head(self.seq, self.record_hash, previous.migrated_through)

    def digest(self) -> str:
        if not all(
            isinstance(v, str)
            for v in (self.prev_hash, self.txid, self.kind, self.transfer, self.result)
        ) or (self.features is not None and not isinstance(self.features, str)):
            raise IntegrityError("invalid_encoding", self.seq)
        # Hash the exact persisted strings, including whitespace. Never re-serialize old models.
        body = json.dumps(
            [
                "aegis-event-v1",
                self.prev_hash,
                self.seq,
                self.txid,
                self.kind,
                self.transfer,
                self.result,
                self.features,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return sha256(body.encode("utf-8")).hexdigest()


SELECT_EVENT = """SELECT e.seq,e.txid,e.kind,e.transfer,e.result,
                a.features,e.prev_hash,e.record_hash
                FROM events e LEFT JOIN evidence a ON a.seq=e.seq """


def events(db: ConnectionType, after: int = 0) -> Iterator[Event]:
    while True:
        sql = SELECT_EVENT + "WHERE e.seq>? ORDER BY e.seq LIMIT ?"
        rows = db.execute(sql, (after, PAGE)).fetchall()
        for row in rows:
            event = Event(*row)
            if not isinstance(event.seq, int):
                raise IntegrityError("invalid_sequence", after + 1)
            yield event
            after = event.seq
        if len(rows) < PAGE:
            return


def check_start(db: ConnectionType) -> None:
    if db.execute("SELECT 1 FROM events WHERE seq<=0 OR seq IS NULL LIMIT 1").fetchone():
        raise IntegrityError("invalid_sequence", 1)


def migrate(db: ConnectionType, tokens: Tokens) -> None:
    """One-time backfill only for identified pre-chain schemas under the journal write lock."""
    if db.execute("SELECT 1 FROM audit_head").fetchone():
        raise IntegrityError("unexpected_checkpoint")
    check_start(db)
    db.execute("ALTER TABLE events ADD COLUMN prev_hash TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE events ADD COLUMN record_hash TEXT NOT NULL DEFAULT ''")
    tip = Head()
    for item in events(db):
        if item.seq != tip.seq + 1:
            raise IntegrityError("legacy_sequence_gap", tip.seq + 1)
        digest = item._replace(prev_hash=tip.record_hash).digest()
        db.execute(
            "UPDATE events SET prev_hash=?,record_hash=? WHERE seq=?",
            (tip.record_hash, digest, item.seq),
        )
        tip = Head(item.seq, digest, item.seq)
    tip.save(db, tokens)


def verify(
    db: ConnectionType, tokens: Tokens, checkpoint: tuple[int, str] | None = None
) -> Verification:
    """Scan one consistent snapshot, optionally pinning a previously exported prefix."""
    tip = Head()
    try:
        check_start(db)
        head = read_head(db, tokens)
        for event in events(db):
            tip = event.check(tip)
            if checkpoint and tip.seq == checkpoint[0] and tip.record_hash != checkpoint[1]:
                raise IntegrityError("external_checkpoint_mismatch", tip.seq)
        if tip.seq != head.seq:
            raise IntegrityError("length_mismatch", min(tip.seq, head.seq) + 1)
        if tip.record_hash != head.record_hash:
            raise IntegrityError("head_hash", tip.seq)
        if checkpoint and tip.seq < checkpoint[0]:
            raise IntegrityError("external_checkpoint_missing", tip.seq + 1)
        return Verification(
            valid=True,
            verified_records=tip.seq,
            head_hash=tip.record_hash,
            migrated_through=head.migrated_through,
        )
    except IntegrityError as error:
        return Verification(
            valid=False, verified_records=tip.seq, first_invalid_seq=error.seq, reason=error.reason
        )
