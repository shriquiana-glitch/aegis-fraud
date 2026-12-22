"""Reconstruct decision-time evidence without modifying the live projection."""

import json
import sqlite3
from collections.abc import Iterator

import networkx as nx
from fastapi import HTTPException, Response

from .audit import IntegrityError, Verification
from .database import ConnectionType
from .engine import Artifact, Engine
from .features import Features
from .graph import WINDOW
from .schema import CaseEdge, CaseGraph, CaseReport, Score, Settlement, Transfer


def _prior_settlements(db: ConnectionType, before: int) -> Iterator[tuple[str, str]]:
    # asyncpg buffers query results. Read bounded pages until the caller reaches the cutoff.
    while True:
        rows = db.execute(
            """SELECT seq,transfer,result FROM events WHERE kind='settle'
               AND seq<? ORDER BY seq DESC LIMIT 128""",
            (before,),
        ).fetchall()
        for _, transfer, result in rows:
            yield transfer, result
        if len(rows) < 128:
            return
        before = int(rows[-1][0])


def reconstruct(
    db: ConnectionType, engine: Engine, txid: str, verification: Verification
) -> CaseReport | None:
    row = db.execute(
        """SELECT e.seq,transfer,result,features,e.prev_hash,e.record_hash FROM events e
           LEFT JOIN evidence a ON a.seq=e.seq WHERE txid=? AND kind='score'""",
        (txid,),
    ).fetchone()
    if not row:
        return None
    seq, raw, result, features, prev_hash, record_hash = row
    if not verification.valid or not 1 <= seq <= verification.verified_records:
        raise IntegrityError("unverified_case", seq)
    tx = Transfer.model_validate_json(raw)
    score = Score.model_validate_json(result)
    if features and score.recommendation == "allow":
        if engine.version != score.model_version:
            saved = db.execute(
                "SELECT artifact FROM models WHERE version=?", (score.model_version,)
            ).fetchone()
            if not saved:
                raise sqlite3.DatabaseError("Missing model archive")
            engine = Engine(Artifact.model_validate_json(saved[0]))
            if engine.version != score.model_version:
                raise sqlite3.DatabaseError("Model archive mismatch")
        score.top_model_factors = engine.explain(Features(*json.loads(features)))

    # Strict sequence bound disambiguates later settlements at the same timestamp.
    cutoff = tx.timestamp - WINDOW
    graph: nx.Graph[str] = nx.Graph()
    graph.add_nodes_from((tx.sender, tx.recipient))
    edges: list[CaseEdge] = []
    for payload, confirmed in _prior_settlements(db, seq):
        at = Settlement.model_validate_json(confirmed).settled_at
        if at <= cutoff:
            break
        previous = Transfer.model_validate_json(payload)
        graph.add_edge(previous.sender, previous.recipient)
        edges.append(
            CaseEdge(
                transaction_id=previous.transaction_id,
                sender=previous.sender,
                recipient=previous.recipient,
                amount_minor=previous.amount_minor,
                settled_at=at,
            )
        )
    nodes = nx.node_connected_component(graph, tx.sender) | nx.node_connected_component(
        graph, tx.recipient
    )
    from .schema import PolicyVersion

    policy = db.execute(
        "SELECT policy FROM policy_audit WHERE version=?", (score.policy_version,)
    ).fetchone()
    return CaseReport(
        chain_verified=verification.valid,
        prev_hash=prev_hash,
        record_hash=record_hash,
        feature_values=Features(*json.loads(features))._asdict() if features else {},
        policy=PolicyVersion.model_validate_json(policy[0]) if policy else None,
        transaction=tx,
        score=score,
        score_sequence=seq,
        graph=CaseGraph(
            start_exclusive=cutoff,
            end_inclusive=tx.timestamp,
            accounts=sorted(nodes),
            settlements=[edge for edge in reversed(edges) if edge.sender in nodes],
        ),
    )


def attachment(report: CaseReport | None) -> Response:
    if report is None:
        raise HTTPException(404, "Unknown transaction")
    txid = report.transaction.transaction_id
    return Response(
        report.model_dump_json(indent=2),
        media_type="application/json",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="SAR-{txid}.json"',
        },
    )
