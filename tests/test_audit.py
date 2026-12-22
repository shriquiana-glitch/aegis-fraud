"""Verify pagination and the authenticated chain tip independently of HTTP."""

import sqlite3
from contextlib import closing

from aegis_fraud import audit
from aegis_fraud.security import Tokens
from aegis_fraud.store import TABLES


def test_paged_scan_rejects_relinked_suffix() -> None:
    tokens = Tokens(b"test-only-key-for-local-ledger-tests")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(TABLES)
        tip = audit.Head()
        for seq in range(1, audit.PAGE + 3):
            event = audit.Event(seq, str(seq), "score", "{}", "{}", None, tip.record_hash, "")
            tip = audit.Head(seq, event.digest())
            db.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                (*event[:5], event.prev_hash, tip.record_hash),
            )
        tip.save(db, tokens)
        assert audit.verify(db, tokens).verified_records == audit.PAGE + 2

        # A consistent suffix still has to agree with the authenticated checkpoint.
        suffix = list(audit.events(db, audit.PAGE))
        first = suffix[0]._replace(result='{"changed":true}')
        for row in (first, suffix[1]._replace(prev_hash=first.digest())):
            db.execute(
                "UPDATE events SET result=?,prev_hash=?,record_hash=? WHERE seq=?",
                (row.result, row.prev_hash, row.digest(), row.seq),
            )
        result = audit.verify(db, tokens)
        assert not result.valid and result.reason == "head_hash"
        db.execute("UPDATE audit_head SET record_hash=?", (row.digest(),))
        assert audit.verify(db, tokens).reason == "checkpoint_authentication"
