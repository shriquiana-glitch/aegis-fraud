import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn

from aegis_fraud.api import create_app
from aegis_fraud.demo import Operation
from aegis_fraud.schema import CaseReport, Score


@contextmanager
def live(model_path: Path, path: Path) -> Iterator[httpx.Client]:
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
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as session:
                yield session
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


AT = "2025-01-01T10:00:00-04:00"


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
            "alice": -1500,
            "bob": 1500,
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
        assert [x.transaction_id for x in report.graph.settlements] == ["one", "two", "three"]
        assert report.graph.accounts == ["alice", "bob", "chris", "exit", "pool"]
        client.post("/v1/settle", json=confirmation("pending")).raise_for_status()
        assert client.get(route).json() == response.json()
        assert client.get("/ui/cases/blocked/sar").status_code == 404
    with live(model_path, path) as client:
        assert client.get(route).json() == response.json()
