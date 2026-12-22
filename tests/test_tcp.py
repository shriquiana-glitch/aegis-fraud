import hmac
import json
import os
import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
import uvicorn

from aegis_fraud.api import create_app
from aegis_fraud.demo import Operation
from aegis_fraud.schema import CaseReport, Score, Transfer
from aegis_fraud.security import Access, Tokens

KEY = "test-only-service-0000000000000000000"
ADMIN = "test-only-admin-00000000000000000000"
VERIFIER = "test-only-verifier-0000000000000000000"
TOKENS = Tokens(b"test-only-salt-32-characters-00001")


@pytest.fixture(autouse=True)
def credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in tuple(os.environ):
        if var.startswith("AEGIS_") and var != "AEGIS_TEST_POSTGRES":
            monkeypatch.delenv(var)
    monkeypatch.setenv("AEGIS_HASH_SALT", TOKENS.key.decode())
    monkeypatch.setenv("AEGIS_API_KEY", KEY)
    monkeypatch.setenv("AEGIS_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("AEGIS_STEP_UP_KEY", VERIFIER)


@contextmanager
def live(model_path: Path, path: Path | None) -> Iterator[httpx.Client]:
    config = uvicorn.Config(create_app(model_path, path), log_level="error")
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, headers={"X-API-Key": KEY}
            ) as session:
                yield session
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


AT = "2025-01-01T10:00:00-04:00"


ANALYST = "test-only-analyst-key-00000000000000000"
ANALYST_HEADERS = {"X-API-Key": ANALYST}
HOOK = "test-only-event-secret-0000000000000000"


def signed(data: bytes, offset: int = 0) -> dict[str, str]:
    stamp = str(int(time.time()) + offset)
    mac = hmac.digest(HOOK.encode(), stamp.encode() + b"." + data, "sha256").hex()
    return {
        "X-Aegis-Timestamp": stamp,
        "X-Aegis-Signature": "sha256=" + mac,
        "Content-Type": "application/json",
    }


def await_receipt(client: httpx.Client, txid: str) -> str:
    for _ in range(100):
        state = client.get("/v1/events/" + txid).raise_for_status().json()["status"]
        if state != "pending":
            return str(state)
        time.sleep(0.05)
    pytest.fail("Inbox delivery did not complete")


@pytest.mark.tcp
def test_governance_webhook_and_privacy(
    model_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "interop.db"
    webhook = "/v1/events/webhook"
    txid = "privateWebhookReference"
    tx = payload(txid, "privateOrigin", "privateMerchant")
    content = json.dumps(tx).encode()
    monkeypatch.setenv("AEGIS_WEBHOOK_SECRET", HOOK)
    with live(model_path, path) as client:
        assert client.get("/v1/model/health").json()["status"] == "no_data"
        valid = signed(content)
        assert (
            client.post(webhook, content=content, headers={**valid, "X-API-Key": "bad"}).status_code
            == 401
        )
        for headers in [
            {"Content-Type": "application/json"},
            signed(content, 3010),
            signed(content, -3010),
            signed(content + b" "),
        ]:
            assert client.post(webhook, content=content, headers=headers).status_code == 401
        assert client.post(webhook, content=b"{}", headers=signed(b"{}")).status_code == 422
        assert client.get("/v1/events/" + txid).status_code == 404

        def deliver(_: int) -> int:
            r = client.post(webhook, content=content, headers=valid)
            assert r.status_code == 202
            return int(r.json()["sequence"])

        with ThreadPoolExecutor(max_workers=4) as pool:
            assert list(pool.map(deliver, range(8))) == [1] * 8
        assert await_receipt(client, txid) == "scored"
        changed = json.dumps({**tx, "amount_minor": 600}).encode()
        assert client.post(webhook, content=changed, headers=signed(changed)).status_code == 409
        assert client.post("/v1/score", json=tx).raise_for_status().json()["transaction_id"] == txid
        late = json.dumps(
            {**tx, "transaction_id": "late7", "timestamp": "2024-01-01T00:00:00Z"}
        ).encode()
        assert client.post(webhook, content=late, headers=signed(late)).status_code == 202
        assert await_receipt(client, "late7") == "late"
        report = client.get("/v1/model/health").raise_for_status().json()
        assert report["sample_size"] == 1 and report["status"] == "alert"
        assert set(report["alerts"]) == {"amount_bob", "model_score"}
        assert report["metrics"]["amount_bob"]["psi"] >= 0.20
        assert client.get("/v1/cases/late7/sar").status_code == 404
    with live(model_path, path) as client:
        assert (
            client.post(webhook, content=content, headers=signed(content)).json()["status"]
            == "scored"
        )
        assert client.get("/v1/model/health").json() == report
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT COUNT(*) FROM events").fetchone() == (1,)
        dump = "".join(db.iterdump())
        assert all(k not in dump for k in [txid, "privateOrigin", "privateMerchant", HOOK])
    finally:
        db.close()


@pytest.mark.tcp
def test_analyst_feedback(
    model_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "feedback.db"
    monkeypatch.setenv("AEGIS_ANALYST_KEY", ANALYST)
    monkeypatch.setenv("AEGIS_ANALYST_USER", "reviewerPrivate")
    export = "/v1/cases/export"
    route = "/v1/cases/caseA/review"
    start = {"status": "under_review", "notes": "privateEvidence7", "expected_revision": 0}
    with live(model_path, path) as client:
        assert client.post("/v1/events/webhook", json={}).status_code == 503
        for endpoint in (route, export):
            assert client.get(endpoint).status_code == 403
        assert client.post(route, json=start).status_code == 403
        assert client.post(route, json=start, headers=ANALYST_HEADERS).status_code == 404
        assert (
            client.post(
                "/v1/score", json=payload("a", "x", "y"), headers=ANALYST_HEADERS
            ).status_code
            == 403
        )
        for name in ("caseA", "caseB"):
            client.post("/v1/score", json=payload(name, "member", "merchant")).raise_for_status()
        client.headers.update(ANALYST_HEADERS)
        assert client.get(route).json() is None
        for extra in [{"notes": "   "}, {"status": "approved"}, {"analyst": "forged"}]:
            assert client.post(route, json={**start, **extra}).status_code == 422
        first = client.post(route, json=start).raise_for_status().json()
        assert first["revision"] == 1 and first["analyst_token"] == TOKENS.digest(
            "analyst", "reviewerPrivate"
        )
        assert first["reviewed_at"].endswith("-04:00")
        assert client.post(route, json=start).json() == first
        assert client.get(export).json()["cases"] == []
        closed = {**start, "status": "confirmed_fraud", "expected_revision": 1}
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(
                pool.map(
                    lambda n: client.post(route, json={**closed, "notes": str(n)}).status_code,
                    [1, 2],
                )
            )
        assert sorted(statuses) == [200, 409]
        assert client.get(route).json()["revision"] == 2
        other = route.replace("caseA", "caseB")
        client.post(other, json={**start, "status": "false_positive"}).raise_for_status()
        writer = sqlite3.connect(path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            page = client.get(export + "?limit=1").raise_for_status()
            assert client.get("/v1/model/health").status_code == 200
        finally:
            writer.close()
        assert "attachment" in page.headers["content-disposition"] and "caseA" not in page.text
        item = page.json()["cases"][0]
        assert item["is_fraud"] and item["case"]["feature_values"]["amount_bob"] == 15
        assert item["case"]["transaction"]["transaction_id"] == TOKENS.digest(
            "transaction", "caseA"
        )
        client.post(other, json={**start, "expected_revision": 1}).raise_for_status()
        params = {"after": page.json()["next_after"], "snapshot": page.json()["snapshot"]}
        old = client.get(export, params=params).raise_for_status().json()
        assert old["next_after"] is None and not old["cases"][0]["is_fraud"]
        assert len(client.get(export).json()["cases"]) == 1
    with live(model_path, path) as client:
        assert client.get(route, headers=ANALYST_HEADERS).json()["status"] == "confirmed_fraud"
        assert client.get(other, headers=ANALYST_HEADERS).json()["status"] == "under_review"
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT COUNT(*) FROM reviews").fetchone() == (4,)
        assert db.execute("SELECT is_fraud FROM gold_labels").fetchall() == [(1,)]
        dump = "".join(db.iterdump())
        assert "privateEvidence7" not in dump and "reviewerPrivate" not in dump
    finally:
        db.close()


def configure_pilot(client: httpx.Client, **changes: object) -> None:
    settings = client.get("/v1/policy").raise_for_status().json()
    settings["expected_version"] = settings.pop("version")
    settings.update(
        user="risk_admin",
        reason="pilot",
        block_threshold=1.0,
        challenge_threshold=0.0,
        velocity_limit=2,
    )
    settings.update(changes)
    client.put("/v1/policy", headers={"X-API-Key": ADMIN}, json=settings).raise_for_status()


@pytest.mark.tcp
def test_shadow_observer(model_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "observer.db"
    monkeypatch.setenv("AEGIS_MODE", "shadow")
    route = "/v1/shadow/alerts"
    a, b, c = [
        {**payload(f"shadowPrivate{i}", "privatePayer", "collector"), "amount_minor": amount}
        for i, amount in enumerate((5000, 20000, 180000))
    ]
    c["qr_payload_mismatch"] = True
    with live(model_path, path) as client:
        configure_pilot(client)
        first = client.post("/v1/score", json=a).raise_for_status().json()
        assert first["decision"] == "allow" and first["recommendation"] == "challenge"
        assert first["mode"] == "shadow"
        assert client.post("/v1/score", json=b).json()["recommendation"] == "block"
    with live(model_path, path) as client:

        def retry(_: int) -> Score:
            return Score.model_validate(client.post("/v1/score", json=c).raise_for_status().json())

        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(retry, range(8)))
        assert all(result == results[0] for result in results)
        last = results[0]
        assert last.decision == "allow" and last.recommendation == "block"
        assert last.bolivia.signals[0].code == "threshold_probing"
        assert client.get(route, headers={"X-API-Key": "bad"}).status_code == 401
        alerts = client.get(route).raise_for_status()
        assert "shadowPrivate" not in alerts.text and "privatePayer" not in alerts.text
        rows = alerts.json()
        assert len(rows) == 3
        assert rows[-1]["transaction_token"] == TOKENS.digest("transaction", "shadowPrivate2")
        assert "threshold_probing" in rows[-1]["signals"]
        assert "qr_payload_mismatch" in rows[-1]["signals"]
        assert client.get(route + "?after=1&limit=1").json() == rows[1:2]
        assert client.get(route + "?after=3").json() == []
        ros = client.get("/v1/cases/shadowPrivate2/ros").raise_for_status().json()
        assert ros["recomendacion"] == "Bloquear" and ros["modo"] == "shadow"
        assert not ros["grafo"]["liquidaciones"]
        for _ in range(2):
            client.post("/v1/settle", json=confirmation("shadowPrivate2")).raise_for_status()
        assert client.get(route).json() == rows
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone() == (4,)
    db.close()


@pytest.mark.tcp
def test_roi_replay(model_path: Path, tmp_path: Path) -> None:
    route = "/v1/simulate/roi"
    path = tmp_path / "simulate.db"
    rows = [
        {
            **payload(str(i), "legit" if i < 2 else "fraudulent", "merchant"),
            "is_fraud": i >= 2,
            "settled": i != 4,
        }
        for i in range(5)
    ]
    with live(model_path, path) as client:
        assert "Shadow Replay" in client.get("/ui").text
        csv = client.get("/ui/example.csv").raise_for_status().content
        headers = {"Content-Type": "text/csv; charset=utf-8"}
        sample = client.post(route, content=csv, headers=headers).raise_for_status().json()
        assert sample["transactions"] == 20 and sample["calendar"]["aguinaldo"] == 20
        assert sample["signals"]["qr_baiting"] == 2
        assert sample["signals"]["threshold_probing"] == 1
        assert sample["signals"]["payday_drain"] == 2
        configure_pilot(client)
        result = client.post(route, json=rows).raise_for_status().json()
        assert result["mode"] == "shadow" and result["policy_version"] == 2
        assert result["recommendations"] == {"allow": 0, "challenge": 2, "block": 3}
        assert result["challenged_customer_pct"] == result["falsely_blocked_customer_pct"] == 100
        assert result["legitimate_challenge_pct"] == result["false_block_pct"] == 50
        assert result["flagged_fraud_bob"] == "45.00"
        assert result["protected_bob"] == "30.00"
        assert result["estimated_avoided_bob"] == "22.50"
        assert result["estimated_cost_bob"] == "111.00"
        assert result["net_savings_bob"] == "-88.50" and result["roi_pct"] == "-79.73"
        assert result["mean_response_ms"] > 0
        free = (
            client.post(
                route + "?fixed_cost_bob=0&challenge_cost_bob=0&challenge_effectiveness=0.7",
                json=rows[2:3],
            )
            .raise_for_status()
            .json()
        )
        assert free["roi_pct"] is None and free["false_block_pct"] is None
        assert free["net_savings_bob"] == "10.50"
        assert client.get("/v1/cases/0/sar").status_code == 404
        assert client.get("/v1/shadow/alerts").json() == []
        assert client.post(route, json=rows, headers={"X-API-Key": "bad"}).status_code == 401
        assert client.post(route + "?challenge_effectiveness=2", json=rows).status_code == 422
        late = {**rows[1], "timestamp": "2024-01-01T00:00:00Z"}
        for bad in [
            [],
            [rows[0], rows[0]],
            [rows[0], late],
            [payload("bad", "a", "b")],
            [{**rows[0], "currency": "USD"}],
        ]:
            assert client.post(route, json=bad).status_code == 422
        assert client.post(route, content=b"test").status_code == 415
        assert client.post(route, json=[{}] * 5001).status_code == 413
        assert client.post(route, headers=headers, content=b"bad,header").status_code == 422
        assert client.post(route, headers=headers, content=b"x" * 2097153).status_code == 413
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM events").fetchone() == (0,)
    db.close()


def payload(txid: str, sender: str, recipient: str) -> dict[str, object]:
    return dict(
        transaction_id=txid,
        sender=sender,
        recipient=recipient,
        device="phone",
        amount_minor=1500,
        channel="qr",
        timestamp=AT,
    )


def confirmation(txid: str) -> dict[str, str]:
    return {"transaction_id": txid, "settled_at": AT}


VERIFY = "/v1/audit/verify"


@pytest.mark.tcp
def test_mobile_integrity_and_ros(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "mobile.db"
    route = "/v1/cases/qr_payload_mismatch/ros"
    with live(model_path, path) as client:
        assert client.get(VERIFY, headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get(VERIFY).json()["verified_records"] == 0
        base = payload("base", "from", "to")
        for invalid in [{"department": "Unknown"}, {"qr_payload_mismatch": "false"}]:
            assert client.post("/v1/score", json=base | invalid).status_code == 422
        assert client.post("/v1/score", json=base).json()["decision"] == "allow"
        old = client.get("/v1/cases/base/ros").json()["clasificacion_regulatoria_preliminar"]
        assert old["departamento"] is None and old["integridad"]["prev_hash"] == "0" * 64
        challenge = (
            client.post(
                "/v1/score",
                json={**payload("abroad", "traveler", "shop"), "is_new_ip_country": True},
            )
            .raise_for_status()
            .json()
        )
        assert challenge["decision"] == "challenge"
        assert "is_new_ip_country" in {r["code"] for r in challenge["challenge_reasons"]}
        for signal in ("accessibility_overlay_active", "qr_payload_mismatch"):
            tx = {
                **payload(signal, signal, "vendor"),
                signal: True,
                "department": "Potosí",
                "is_new_ip_country": True,
            }
            decision = client.post("/v1/score", json=tx).raise_for_status().json()
            assert decision["decision"] == "block"
            assert signal in {r["code"] for r in decision["triggered_rules"]}
            assert client.post("/v1/score", json=tx).json() == decision
            assert client.post("/v1/score", json={**tx, signal: False}).status_code == 409
            assert client.post("/v1/settle", json=confirmation(signal)).status_code == 409
        report = client.get(route).raise_for_status().json()
        html = client.get(route + "?format=html").raise_for_status().text
        assert report["telemetria"]["qr_payload_mismatch"] is True
        section = report["clasificacion_regulatoria_preliminar"]
        assert section["departamento"] == "Potosí" and "Bolivia" in section["alcance_geografico"]
        assert section["delito_precedente_sugerido"] == (
            "Art. 185 Bis CP - Estafas y otras defraudaciones / Fraude Digital"
        )
        assert "legitimación" in section["nota_juridica"]
        assert "remisión confidencial a la UIF" in section["aviso_cumplimiento"]
        proof = section.pop("integridad")
        assert all(value in html for value in section.values())
        assert proof["verificada"] and proof["secuencia"] == 4
        assert proof["prev_hash"] in html and proof["record_hash"] in html
        assert "quishing" in html
        audit = client.get(VERIFY).raise_for_status().json()
        assert audit["valid"] and audit["verified_records"] == 4
        assert audit["head_hash"] == proof["record_hash"]
    with closing(sqlite3.connect(path)) as db:
        previous = "0" * 64
        for row in db.execute(
            """SELECT seq,txid,kind,transfer,result,features,prev_hash,record_hash
            FROM events LEFT JOIN evidence USING(seq) ORDER BY seq"""
        ):
            assert previous == row[-2]
            body = json.dumps(
                ["aegis-event-v1", previous, *row[:-2]], ensure_ascii=False, separators=(",", ":")
            )
            previous = sha256(body.encode()).hexdigest()
            assert previous == row[-1]
        assert previous == audit["head_hash"]


@pytest.mark.tcp
@pytest.mark.parametrize(
    ("sql", "reason", "seq"),
    [
        ("UPDATE events SET result='{}' WHERE seq=2", "record_hash", 2),
        ("UPDATE events SET transfer='{}' WHERE seq=1", "record_hash", 1),
        ("UPDATE events SET prev_hash='bad' WHERE seq=3", "previous_hash", 3),
        ("DELETE FROM evidence WHERE seq=1", "record_hash", 1),
        ("DELETE FROM events WHERE seq=2", "sequence_gap", 2),
        ("DELETE FROM events WHERE seq=3", "length_mismatch", 3),
        ("DELETE FROM events", "length_mismatch", 1),
        ("UPDATE audit_head SET seq=0", "checkpoint_authentication", None),
        ("DELETE FROM audit_head", "missing_checkpoint", None),
    ],
)
def test_tampered_journal(
    model_path: Path, tmp_path: Path, sql: str, reason: str, seq: int | None
) -> None:
    path = tmp_path / "tampered.db"
    with live(model_path, path) as client:
        client.post("/v1/score", json=payload("a", "sender", "shop")).raise_for_status()
        client.post("/v1/settle", json=confirmation("a")).raise_for_status()
        head = client.get(VERIFY).json()
        assert head["valid"] and head["verified_records"] == 2
        client.post("/v1/score", json=payload("b", "customer", "market")).raise_for_status()
        pin = {"checkpoint_seq": "2", "checkpoint_hash": str(head["head_hash"])}
        assert client.get(VERIFY, params=pin).json()["valid"]
        assert client.get(VERIFY, params={"checkpoint_seq": 2}).status_code == 422
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(sql)
        result = client.get(VERIFY).raise_for_status()
        assert result.headers["cache-control"] == "no-store"
        data = result.json()
        assert not data["valid"] and data["reason"] == reason and data["first_invalid_seq"] == seq
        for export in ("ros", "sar", "ros?format=html"):
            assert client.get("/v1/cases/a/" + export).status_code == 409
    with live(model_path, path) as client:
        assert client.get(VERIFY).json() == data
        assert client.post("/v1/score", json=payload("c", "one", "two")).status_code == 409


@pytest.mark.tcp
def test_legacy_cutover_and_external_checkpoint(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    tx = payload("original", "member", "merchant")
    with live(model_path, path) as client:
        first = client.post("/v1/score", json=tx).raise_for_status().json()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE audit_head")
        for column in ("prev_hash", "record_hash"):
            db.execute(f"ALTER TABLE events DROP COLUMN {column}")
        db.execute("UPDATE ledger_identity SET marker=?", (TOKENS.digest("ledger", "aegis-v5"),))
        db.execute(
            "UPDATE events SET transfer=?",
            (
                json.dumps(
                    TOKENS.transfer(Transfer.model_validate(tx)).model_dump(
                        mode="json", exclude_none=True
                    )
                ),
            ),
        )
    with live(model_path, path) as client:
        old = client.get(VERIFY).json()
        assert old["valid"] and old["migrated_through"] == 1
        assert client.post("/v1/score", json=tx).json() == first
        with (
            closing(sqlite3.connect(path)) as db,
            closing(sqlite3.connect(tmp_path / "old.db")) as backup,
        ):
            db.backup(backup)
        client.post("/v1/settle", json=confirmation("original")).raise_for_status()
        latest = client.get(VERIFY).json()
        assert latest["valid"] and latest["verified_records"] == 2
    with live(model_path, tmp_path / "old.db") as client:
        assert client.get(VERIFY).json() == old
        pin = {"checkpoint_seq": "2", "checkpoint_hash": str(latest["head_hash"])}
        assert client.get(VERIFY, params=pin).json()["reason"] == "external_checkpoint_missing"
        pin["checkpoint_seq"] = "1"
        assert client.get(VERIFY, params=pin).json()["reason"] == "external_checkpoint_mismatch"


@pytest.mark.tcp
def test_local_policy_changes_require_step_up(model_path: Path, tmp_path: Path) -> None:
    with live(model_path, tmp_path / "local.db") as client:
        configure_pilot(
            client,
            challenge_threshold=0.9999,
            qr_daily_limit_bob="1000",
            bonus_dates=["2026-01-18"],
        )
        tx = {
            **payload("weekend", "member", "recipient"),
            "amount_minor": 90000,
            "timestamp": "2026-01-18T13:00:00-04:00",
            "recipient_created_at": "2026-01-17T13:00:00-04:00",
        }
        result = Score.model_validate(client.post("/v1/score", json=tx).raise_for_status().json())
        assert result.mode == "enforce" and result.decision == result.recommendation == "challenge"
        assert result.bolivia.calendar == ["bono"]
        assert [x.code for x in result.challenge_reasons] == ["qr_baiting"]
        assert (
            client.post(
                "/v1/settle", json={"transaction_id": "weekend", "settled_at": tx["timestamp"]}
            ).status_code
            == 409
        )
        override = {
            **tx,
            "sender": "another",
            "transaction_id": "override",
            "daily_limit_minor": 200000,
        }
        assert client.post("/v1/score", json=override).json()["decision"] == "allow"


@pytest.mark.tcp
def test_live_scoring(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "live.db"
    with live(model_path, path) as client:
        route = "/v1/score"
        body = payload("first", "s1", "pool")
        response = client.post(route, json=body)
        assert response.status_code == 200
        assert client.post(route, json=body).json() == response.json()
        assert client.post(route, json={**body, "amount_minor": -1}).status_code == 422
        assert client.post(route, json={**body, "recipient": "other"}).status_code == 409
        late = {**body, "transaction_id": "late", "timestamp": "2025-01-01T09:00:00-04:00"}
        assert client.post(route, json=late).status_code == 409
        assert client.post("/v1/settle", json=confirmation("missing")).status_code == 404
        for sender in ("s2", "s3"):
            assert client.post(route, json=payload(sender, sender, "pool")).status_code == 200
        pending = client.post(route, json=payload("pending", "pool", "exit")).json()
        assert not pending["triggered_rules"]
        for txid in ("first", "s2", "s3"):
            assert client.post("/v1/settle", json=confirmation(txid)).status_code == 200

    with live(model_path, path) as client:
        result = Score.model_validate(
            client.post(route, json=payload("out", "pool", "exit")).json()
        )
        assert result.decision == "block"
        assert result.triggered_rules[0].code == "rapid_forwarding"
        assert client.post("/v1/settle", json=confirmation("out")).status_code == 409
        assert client.post(route, json=body).json() == response.json()
        assert client.post("/v1/settle", json=confirmation("first")).status_code == 200
        other = {"transaction_id": "first", "settled_at": "2025-01-01T10:05:00-04:00"}
        assert client.post("/v1/settle", json=other).status_code == 409


@pytest.mark.tcp
def test_concurrent_idempotency(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "shared.db"
    body = payload("once", "alice", "bob")
    # Two independent connections and projections share one database.
    with live(model_path, path) as a, live(model_path, path) as b:

        def send(i: int) -> dict[str, object]:
            client = a if i % 2 else b
            result = client.post("/v1/score", json=body).raise_for_status().json()
            assert result["decision"] == "allow"
            client.post("/v1/settle", json=confirmation("once")).raise_for_status()
            return dict(result)

        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(send, range(24)))
        assert all(row == responses[0] for row in responses)

        def unique(i: int) -> str:
            client = a if i % 2 else b
            row = client.post("/v1/score", json=payload(f"new{i}", "alice", f"to{i}"))
            return str(row.raise_for_status().json()["decision"])

        with ThreadPoolExecutor(max_workers=4) as pool:
            decisions = list(pool.map(unique, range(8)))
        assert decisions.count("allow") == 2

    with live(model_path, path) as client:
        assert client.post("/v1/score", json=body).json() == responses[0]
        assert client.post("/v1/settle", json=confirmation("once")).status_code == 200
    db = sqlite3.connect(path)
    try:
        assert dict(db.execute("SELECT account,net_minor FROM balances")) == {
            TOKENS.digest("account", "alice"): -1500,
            TOKENS.digest("account", "bob"): 1500,
        }
        counts = dict(db.execute("SELECT kind,count(*) FROM events GROUP BY kind"))
        assert counts == {"settle": 1, "score": 9}
    finally:
        db.close()


@pytest.mark.tcp
def test_dashboard_stream_and_isolation(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "real.sqlite3"
    with live(model_path, path) as client:
        page = client.get("/ui")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert "connect-src 'self'" in page.headers["content-security-policy"]
        assert 'id="graph"' in page.text and "<script src=" not in page.text
        assert "Descargar Expediente SAR (JSON)" in page.text
        assert "Exportar Dossier ROS" in page.text
        assert client.post("/ui/demo/unknown").status_code == 422
        assert client.post("/ui/retry/missing").status_code == 404
        cases: dict[str, list[Operation]] = {}
        for name in ("qr", "ato", "smishing", "ring"):
            with client.stream("POST", f"/ui/demo/{name}") as response:
                assert response.status_code == 200
                assert "ndjson" in response.headers["content-type"]
                cases[name] = [
                    Operation.model_validate_json(line) for line in response.iter_lines()
                ]
            for event in cases[name]:
                assert event.elapsed_ms >= 0
                assert event.transfer.transaction_id == event.score.transaction_id
                assert event.settled == (event.score.decision == "allow")
                assert not event.replayed
        assert len(cases["ring"]) == 6
        demo_id = cases["ring"][-1].transfer.transaction_id
        assert client.get(f"/v1/cases/{demo_id}/sar").status_code == 404
        assert client.get(f"/v1/cases/{demo_id}/ros").status_code == 404
        assert (
            client.get(f"/ui/cases/{demo_id}/ros").headers["content-type"].startswith("text/html")
        )
        case = client.get(f"/ui/cases/{demo_id}/sar").raise_for_status()
        assert case.json()["score"]["transaction_id"] == demo_id
        assert cases["qr"][0].settled
        assert "device_amount" in {r.code for r in cases["ato"][0].score.triggered_rules}
        smish = cases["smishing"][0].transfer
        assert smish.device == "usual-phone" and smish.available_balance_minor
        assert smish.amount_minor / smish.available_balance_minor > 0.95
        for original in (cases["qr"][0], cases["ato"][0], cases["ring"][-1]):
            route = f"/ui/retry/{original.transfer.transaction_id}"
            repeated = Operation.model_validate(client.post(route).raise_for_status().json())
            assert repeated.replayed and repeated.score == original.score
            assert repeated.settled == original.settled
        assert client.post("/v1/settle", json=confirmation(smish.transaction_id)).status_code == 404
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT count(*) FROM events").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM balances").fetchone() == (0,)
    finally:
        db.close()


@pytest.mark.tcp
def test_case_snapshot_selection_and_restart(model_path: Path, tmp_path: Path) -> None:
    path = tmp_path / "sar.db"
    with live(model_path, path) as client:
        assert client.get("/v1/cases/missing/sar").status_code == 404
        for key, src, dst in [
            ("old", "past", "pool"),
            ("noise", "u", "v"),
            ("one", "alice", "pool"),
            ("two", "bob", "pool"),
            ("three", "chris", "pool"),
        ]:
            at = "2025-01-01T09:50:00-04:00" if key == "old" else AT
            client.post(
                "/v1/score", json={**payload(key, src, dst), "timestamp": at}
            ).raise_for_status()
            client.post(
                "/v1/settle", json={"transaction_id": key, "settled_at": at}
            ).raise_for_status()
        client.post("/v1/score", json=payload("pending", "p", "pool")).raise_for_status()
        score = client.post("/v1/score", json=payload("blocked", "pool", "exit")).json()
        route = "/v1/cases/blocked/sar"
        response = client.get(route).raise_for_status()
        assert response.headers["cache-control"] == "no-store"
        assert "SAR-blocked.json" in response.headers["content-disposition"]
        report = CaseReport.model_validate(response.json())
        assert report.score == Score.model_validate(score)
        assert report.score.decision == "block" and report.score.triggered_rules
        assert [x.transaction_id for x in report.graph.settlements] == [
            TOKENS.digest("transaction", k) for k in ("one", "two", "three")
        ]
        assert report.graph.accounts == sorted(
            TOKENS.digest("account", k) for k in ("alice", "bob", "chris", "exit", "pool")
        )
        client.post("/v1/settle", json=confirmation("pending")).raise_for_status()
        assert client.get(route).json() == response.json()
        assert client.get("/ui/cases/blocked/sar").status_code == 404
        ros = client.get("/v1/cases/blocked/ros").json()
        assert len(ros["grafo"]["liquidaciones"]) == 3
        assert ros["reglas"] and ros["decision"] == "Bloquear"
    with live(model_path, path) as client:
        assert client.get(route).json() == response.json()


@pytest.mark.tcp
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_control_plane_and_step_up(
    backend: str, model_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path: Path | None = tmp_path / "private.db"
    monkeypatch.setenv("AEGIS_ANALYST_KEYS", json.dumps({"reviewer": ANALYST}))
    monkeypatch.setenv("AEGIS_WEBHOOK_SECRET", HOOK)
    if backend == "postgres":
        dsn = os.getenv("AEGIS_TEST_POSTGRES")
        if not dsn:
            pytest.skip("Use an empty PostgreSQL test database via AEGIS_TEST_POSTGRES")
        monkeypatch.setenv("AEGIS_DATABASE_URL", dsn)
        if os.getenv("TEST_PG_SECRET_FILE"):
            monkeypatch.setenv("AEGIS_PG_PASSWORD_FILE", os.environ["TEST_PG_SECRET_FILE"])
        path = None
    admin = {"X-API-Key": ADMIN}
    verified = {"X-API-Key": VERIFIER}
    body = {
        **payload("casePrivate901", "originPrivate900", "destPrivate901"),
        "device": "handsetPrivate902",
    }
    at = "/v1/score"
    route = "/v1/cases/casePrivate901/ros"
    with live(model_path, path) as a, live(model_path, path) as b:
        for url in ("/v1/policy", route, "/ui"):
            assert a.get(url, headers={"X-API-Key": "wrong"}).status_code == 401
        assert (
            httpx.post(str(a.base_url).rstrip("/") + at, json=body, trust_env=False).status_code
            == 401
        )
        assert a.post(at, json=body, headers=verified).status_code == 403
        current = a.get("/v1/policy").raise_for_status().json()
        update = {
            **current,
            "user": "risk_admin",
            "reason": "calibration",
            "challenge_threshold": 0.0,
            "block_threshold": 1.0,
            "velocity_limit": 2,
            "velocity_window_seconds": 300,
        }
        update["expected_version"] = update.pop("version")
        assert a.put("/v1/policy", json=update).status_code == 403
        assert (
            a.put("/v1/policy", headers=admin, json={**update, "user": "not-admin"}).status_code
            == 403
        )
        wrong = {**update, "challenge_threshold": 0.7, "block_threshold": 0.6}
        assert a.put("/v1/policy", headers=admin, json=wrong).status_code == 422
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(
                pool.map(
                    lambda c: c.put("/v1/policy", headers=admin, json=update).status_code, [a, b]
                )
            )
        assert sorted(outcomes) == [200, 409]
        assert b.get("/v1/policy").json()["version"] == 2
        result = b.post(at, json=body).raise_for_status().json()
        assert result["decision"] == "challenge" and result["policy_version"] == 2
        assert result["challenge_reasons"][0]["code"] == "medium_risk"
        settlement = confirmation("casePrivate901")
        assert a.post("/v1/settle", json=settlement).status_code == 409
        settlement["step_up_reference"] = "verifiedPrivate901"
        assert a.post("/v1/settle", json=settlement).status_code == 403
        for client in (a, b):
            assert client.post("/v1/settle", headers=verified, json=settlement).status_code == 200
        retry = {**body, "transaction_id": "next", "sender": "next-source"}
        assert a.post(at, json=retry).json()["decision"] == "challenge"
        assert (
            a.post(
                "/v1/settle", headers=verified, json={**settlement, "transaction_id": "next"}
            ).status_code
            == 409
        )
        later = {**body, "transaction_id": "later", "timestamp": "2025-01-01T10:03:00-04:00"}
        block = a.post(at, json=later).json()
        assert block["decision"] == "block" and block["triggered_rules"][0]["code"] == "velocity"
        assert (
            b.post(
                "/v1/settle", headers=verified, json={**settlement, "transaction_id": "later"}
            ).status_code
            == 409
        )
        change = {**update, "challenge_threshold": 0.8, "expected_version": 2, "reason": "review"}
        assert a.put("/v1/policy", headers=admin, json=change).status_code == 200
        assert b.post(at, json=body).json() == result
        ros = a.get(route).raise_for_status().json()
        assert ros["operacion"]["monto"] == "BOB 15,00"
        assert ros["operacion"]["hora_bolivia"].endswith("-04:00")
        assert ros["version_politica"] == 2 and ros["umbral_verificacion"] == 0
        assert ros["factores_treeshap"] and ros["reglas"] and not ros["grafo"]["liquidaciones"]
        html = a.get(route + "?format=html").raise_for_status()
        assert "@media print" in html.text and "Operación Sospechosa" in html.text
        assert html.headers["cache-control"] == "no-store"
        assert "originPrivate900" not in html.text and "handsetPrivate902" not in html.text
    with live(model_path, path) as client:
        assert client.get(route).json() == ros
        assert client.get("/v1/policy").json()["version"] == 3
        data = json.dumps(
            {**body, "transaction_id": "async-transfer", "timestamp": "2025-01-01T10:04:00-04:00"}
        ).encode()
        client.post("/v1/events/webhook", content=data, headers=signed(data)).raise_for_status()
        assert await_receipt(client, "async-transfer") == "scored"
        assert client.get("/v1/model/health").json()["sample_size"] == 4
        verdict = {"status": "false_positive", "notes": "Evidence checked by team"}
        report = client.post("/v1/cases/later/review", json=verdict, headers=ANALYST_HEADERS)
        assert report.raise_for_status().json()["analyst_token"] == TOKENS.digest(
            "analyst", "reviewer"
        )
        batch = client.get("/v1/cases/export", headers=ANALYST_HEADERS).raise_for_status().json()
        assert len(batch["cases"]) == 1 and not batch["cases"][0]["is_fraud"]
        assert batch["cases"][0]["case"]["score"]["decision"] == "block"
        state = client.get(VERIFY, headers=ANALYST_HEADERS).raise_for_status().json()
        assert state["valid"] and state["verified_records"] == 5
    if path is not None:
        db = sqlite3.connect(path)
        try:
            dump = "".join(db.iterdump())
            assert not any(
                word in dump
                for word in (
                    "originPrivate900",
                    "destPrivate901",
                    "handsetPrivate902",
                    "casePrivate901",
                    "verifiedPrivate901",
                    KEY,
                    ADMIN,
                    VERIFIER,
                )
            )
            digest = hmac.digest(TOKENS.key, b"account\x00originPrivate900", "sha256").hex()
            assert dict(db.execute("SELECT * FROM balances"))[digest] == -1500
            audit = db.execute(
                "SELECT actor,reason,changed_at FROM policy_audit ORDER BY version"
            ).fetchall()
            assert len(audit) == 3 and audit[1][:2] == (
                TOKENS.digest("operator", "risk_admin"),
                "calibration",
            )
            assert datetime.fromisoformat(audit[1][2]).utcoffset() == timedelta(hours=-4)
        finally:
            db.close()


@pytest.mark.tcp
def test_smishing_challenge_below_band(model_path: Path, tmp_path: Path) -> None:
    with live(model_path, tmp_path / "challenge.db") as client:
        settings = client.get("/v1/policy").json()
        settings["expected_version"] = settings.pop("version")
        settings.update(
            user="risk_admin", reason="pilot", block_threshold=1.0, challenge_threshold=0.9999
        )
        client.put("/v1/policy", headers={"X-API-Key": ADMIN}, json=settings).raise_for_status()
        first = payload("prior", "member", "merchant")
        client.post("/v1/score", json=first).raise_for_status()
        client.post("/v1/settle", json=confirmation("prior")).raise_for_status()
        tx = {**payload("now", "member", "new-payee"), "available_balance_minor": 1600}
        result = client.post("/v1/score", json=tx).raise_for_status().json()
        assert result["decision"] == "challenge"
        assert [r["code"] for r in result["challenge_reasons"]] == ["smishing_drain"]


@pytest.mark.tcp
def test_local_mode_is_explicit_and_loopback_only(
    model_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("AEGIS_API_KEY", "AEGIS_ADMIN_KEY", "AEGIS_STEP_UP_KEY"):
        monkeypatch.delenv(key)
    with pytest.raises(ValueError, match="AEGIS_API_KEY"):
        Access.load()
    monkeypatch.setenv("AEGIS_LOCAL_DEMO", "1")
    with live(model_path, tmp_path / "local.db") as client:
        client.headers.pop("x-api-key")
        assert client.get("/v1/policy").status_code == 200
        assert client.get("/v1/policy", headers={"Host": "untrusted.example"}).status_code == 401
        assert client.get("/v1/policy", headers={"X-Forwarded-For": "192.0.2.1"}).status_code == 401
