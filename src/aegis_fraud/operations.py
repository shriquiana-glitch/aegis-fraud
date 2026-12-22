"""Governance operations executed inside the ledger's serialized SQL transaction."""

from collections.abc import Callable
from datetime import datetime
from secrets import token_bytes
from typing import Literal

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field

from . import audit
from .cases import reconstruct
from .database import ConnectionType
from .drift import WINDOW, Health, monitor
from .engine import Engine
from .features import LOCAL, OutOfOrder
from .schema import CaseReport, Score, Transfer
from .security import Tokens

TABLES = """
CREATE TABLE IF NOT EXISTS reviews(
 seq BIGINT PRIMARY KEY, txid TEXT NOT NULL, revision INTEGER NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('confirmed_fraud','false_positive','under_review')),
 analyst TEXT NOT NULL, reviewed_at TEXT NOT NULL, sealed_notes TEXT NOT NULL,
 UNIQUE(txid, revision)
);
CREATE VIEW IF NOT EXISTS gold_labels AS
 SELECT r.txid, e.seq AS score_sequence, a.features, r.revision, r.reviewed_at,
 CASE WHEN r.status='confirmed_fraud' THEN 1 ELSE 0 END AS is_fraud
 FROM reviews r JOIN events e ON e.txid=r.txid AND e.kind='score'
 JOIN evidence a ON e.seq=a.seq
 WHERE r.status <> 'under_review'
 AND NOT EXISTS (SELECT 1 FROM reviews n WHERE n.txid=r.txid AND n.revision>r.revision);
CREATE TABLE IF NOT EXISTS inbox(
 seq BIGINT PRIMARY KEY, txid TEXT UNIQUE NOT NULL, transfer TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','scored','late','conflict'))
);
CREATE INDEX IF NOT EXISTS inbox_state_seq ON inbox(state,seq);
"""


class Conflict(ValueError):
    pass


class UnknownTransfer(LookupError):
    pass


class BacklogFull(Exception):
    pass


type Verdict = Literal["confirmed_fraud", "false_positive", "under_review"]


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Verdict
    notes: str = Field(min_length=1, max_length=2000)
    expected_revision: int | None = Field(default=None, ge=0, strict=True)


class Review(BaseModel):
    sequence: int
    revision: int
    status: Verdict
    analyst_token: str
    reviewed_at: datetime
    notes: str


class ClosedCase(BaseModel):
    review: Review
    is_fraud: bool
    case: CaseReport


class ExportPage(BaseModel):
    snapshot: int
    cases: list[ClosedCase]
    next_after: int | None


class Receipt(BaseModel):
    sequence: int
    status: Literal["pending", "scored", "late", "conflict"]


class Operations:
    def __init__(
        self,
        db: ConnectionType,
        engine: Engine,
        tokens: Tokens,
        score: Callable[[list[Transfer]], list[Score | Conflict | OutOfOrder]] | None = None,
    ):
        self.db = db
        self.engine = engine
        self.tokens = tokens
        self.score = score

    def _cipher(self) -> AESGCM:
        return AESGCM(bytes.fromhex(self.tokens.digest("review-notes", "v1")))

    def _integer(self, sql: str) -> int:
        row = self.db.execute(sql).fetchone()
        assert row is not None
        return int(row[0])

    def _record(
        self,
        txid: str,
        seq: int,
        revision: int,
        status: Verdict,
        analyst: str,
        at: str,
        encoded: str,
    ) -> Review:
        sealed = bytes.fromhex(encoded)
        aad = f"{txid}:{seq}:{revision}:{status}:{analyst}:{at}".encode()
        notes = self._cipher().decrypt(sealed[:12], sealed[12:], aad).decode()
        return Review(
            sequence=seq,
            revision=revision,
            status=status,
            analyst_token=analyst,
            reviewed_at=datetime.fromisoformat(at),
            notes=notes,
        )

    def review(
        self, transaction_id: str, user: str, change: ReviewInput | None = None
    ) -> Review | None:
        txid = self.tokens.digest("transaction", transaction_id)
        if not self.db.execute(
            "SELECT 1 FROM events WHERE txid=? AND kind='score'", (txid,)
        ).fetchone():
            raise UnknownTransfer("Unknown transaction")
        row = self.db.execute(
            """SELECT seq,revision,status,analyst,reviewed_at,sealed_notes
            FROM reviews WHERE txid=? ORDER BY revision DESC LIMIT 1""",
            (txid,),
        ).fetchone()
        last = self._record(txid, *row) if row else None
        if change is None:
            return last
        actor = self.tokens.digest("analyst", user)
        revision = last.revision if last else 0
        if last and (last.status, last.notes, last.analyst_token) == (
            change.status,
            change.notes,
            actor,
        ):
            return last
        if change.expected_revision != revision and (last or change.expected_revision is not None):
            raise Conflict("Read the current review and provide its revision")
        seq = self._integer("SELECT COALESCE(MAX(seq),0)+1 FROM reviews")
        revision += 1
        at = datetime.now(LOCAL).isoformat()
        nonce = token_bytes(12)
        aad = f"{txid}:{seq}:{revision}:{change.status}:{actor}:{at}".encode()
        sealed = (nonce + self._cipher().encrypt(nonce, change.notes.encode(), aad)).hex()
        self.db.execute(
            "INSERT INTO reviews VALUES (?,?,?,?,?,?,?)",
            (seq, txid, revision, change.status, actor, at, sealed),
        )
        return self._record(txid, seq, revision, change.status, actor, at, sealed)

    def export(self, after: int, limit: int, snapshot: int | None) -> ExportPage:
        verification = self.require_integrity()
        current = self._integer("SELECT COALESCE(MAX(seq),0) FROM reviews")
        until = current if snapshot is None else min(current, snapshot)
        rows = self.db.execute(
            """SELECT txid,seq,revision,status,analyst,reviewed_at,sealed_notes
            FROM reviews r WHERE seq>? AND seq<=? AND status<>'under_review'
            AND NOT EXISTS(SELECT 1 FROM reviews n
                WHERE n.txid=r.txid AND n.revision>r.revision AND n.seq<=?)
            ORDER BY seq LIMIT ?""",
            (after, until, until, limit + 1),
        ).fetchall()
        cases = []
        for row in rows[:limit]:
            review = self._record(*row)
            report = reconstruct(self.db, self.engine, row[0], verification)
            if report is None:
                raise UnknownTransfer("Missing case")
            cases.append(
                ClosedCase(review=review, is_fraud=review.status == "confirmed_fraud", case=report)
            )
        return ExportPage(
            snapshot=until,
            cases=cases,
            next_after=cases[-1].review.sequence if len(rows) > limit else None,
        )

    def require_integrity(self) -> audit.Verification:
        result = audit.verify(self.db, self.tokens)
        if not result.valid:
            raise audit.IntegrityError(result.reason or "invalid", result.first_invalid_seq)
        return result

    def verified_case(self, transaction_id: str) -> CaseReport | None:
        # Read the chain, evidence and linked settlements in one SQL snapshot.
        verification = self.require_integrity()
        txid = self.tokens.digest("transaction", transaction_id)
        report = reconstruct(self.db, self.engine, txid, verification)
        if report:
            report.transaction = report.transaction.model_copy(
                update={"transaction_id": transaction_id}
            )
            report.score.transaction_id = transaction_id
        return report

    def health(self) -> Health:
        version = self.engine.version
        recent = []
        for raw, result in self.db.execute(
            "SELECT transfer,result FROM events WHERE kind='score' ORDER BY seq DESC LIMIT ?",
            (WINDOW,),
        ):
            score = Score.model_validate_json(result)
            if score.model_version == version:
                recent.append(
                    (Transfer.model_validate_json(raw).amount_minor / 100, score.model_score)
                )
        return monitor(version, self.engine.artifact.baseline, recent)

    def enqueue(self, raw: Transfer) -> Receipt:
        tx = self.tokens.transfer(raw)
        existing = self.db.execute(
            "SELECT seq,state,transfer FROM inbox WHERE txid=?", (tx.transaction_id,)
        ).fetchone()
        if existing:
            if Transfer.model_validate_json(existing[2]) != tx:
                raise Conflict("Transaction ID already used with different fields")
            return Receipt(sequence=existing[0], status=existing[1])
        prior = self.db.execute(
            "SELECT transfer FROM events WHERE txid=? AND kind='score'", (tx.transaction_id,)
        ).fetchone()
        if prior and Transfer.model_validate_json(prior[0]) != tx:
            raise Conflict("Transaction ID already scored with different fields")
        if self._integer("SELECT COUNT(*) FROM inbox WHERE state='pending'") >= 10000:
            raise BacklogFull
        seq = self._integer("SELECT COALESCE(MAX(seq),0)+1 FROM inbox")
        receipt = Receipt(sequence=seq, status="scored" if prior else "pending")
        self.db.execute(
            "INSERT INTO inbox VALUES (?,?,?,?)",
            (seq, tx.transaction_id, tx.model_dump_json(), receipt.status),
        )
        return receipt

    def receipt(self, transaction_id: str) -> Receipt:
        txid = self.tokens.digest("transaction", transaction_id)
        row = self.db.execute("SELECT seq,state FROM inbox WHERE txid=?", (txid,)).fetchone()
        if not row:
            raise UnknownTransfer("Unknown delivery")
        return Receipt(sequence=row[0], status=row[1])

    def consume(self) -> bool:
        if self.score is None:
            raise RuntimeError("Scoring requires a writer transaction")
        rows = self.db.execute("""SELECT seq,transfer FROM inbox WHERE state='pending'
                               ORDER BY seq LIMIT 16""").fetchall()
        if not rows:
            return False
        results = self.score([Transfer.model_validate_json(row[1]) for row in rows])
        for row, result in zip(rows, results, strict=True):
            state = (
                "late"
                if isinstance(result, OutOfOrder)
                else ("conflict" if isinstance(result, Conflict) else "scored")
            )
            self.db.execute("UPDATE inbox SET state=? WHERE seq=?", (state, row[0]))
        return True
