import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn

from aegis_fraud.api import create_app
from aegis_fraud.schema import Score
from aegis_fraud.synthetic import generate


@pytest.fixture
def client(model_path: Path) -> Iterator[httpx.Client]:
    config = uvicorn.Config(create_app(model_path), log_level="error")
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


@pytest.mark.tcp
def test_live_scoring(client: httpx.Client) -> None:
    route = "/v1/score"
    body = next(generate()).transfer.model_dump(mode="json")
    body.update(sender="s1", recipient="pool", timestamp="2025-01-01T10:00:00-04:00")
    response = client.post(route, json=body)
    assert response.status_code == 200
    assert client.post(route, json=body).json() == response.json()
    assert client.post(route, json={**body, "amount_minor": -1}).status_code == 422
    assert client.post(route, json={**body, "recipient": "other"}).status_code == 409
    late = {**body, "transaction_id": "late", "timestamp": "2025-01-01T09:00:00-04:00"}
    assert client.post(route, json=late).status_code == 409
    for sender in ("s2", "s3"):
        body.update(transaction_id=sender, sender=sender)
        assert client.post(route, json=body).status_code == 200
    body.update(transaction_id="out", sender="pool", recipient="exit")
    result = Score.model_validate(client.post(route, json=body).json())
    assert result.decision == "block"
    assert result.triggered_rules[0].code == "rapid_forwarding"
