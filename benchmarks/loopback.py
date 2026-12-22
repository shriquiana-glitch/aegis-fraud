"""Measure a warm, single-client local HTTP stream against an isolated server."""

import socket
import threading
import time
from pathlib import Path
from secrets import token_bytes, token_hex
from tempfile import TemporaryDirectory

import httpx
import numpy as np
import uvicorn

from aegis_fraud.api import create_app
from aegis_fraud.security import Access, Tokens
from aegis_fraud.synthetic import generate


def main() -> None:
    with TemporaryDirectory() as directory:
        measure(Path(directory) / "benchmark.sqlite3")


def measure(path: Path) -> None:
    samples: list[float] = []
    key = token_hex(32)
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(
                db_path=path,
                access=Access(
                    Tokens(token_bytes(32)), {"service": key.encode()}, False, "benchmark"
                ),
            ),
            log_level="error",
        )
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("Server failed to start. Train the model first.")
                time.sleep(0.01)
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, headers={"X-API-Key": key}
            ) as client:
                for i, event in enumerate(generate(seed=2026, days=1)):
                    payload = event.transfer.model_dump(mode="json")
                    start = time.perf_counter_ns()
                    response = client.post("/v1/score", json=payload)
                    elapsed = (time.perf_counter_ns() - start) / 1e6
                    response.raise_for_status()
                    if response.json()["decision"] == "allow":
                        client.post(
                            "/v1/settle",
                            json={
                                "transaction_id": payload["transaction_id"],
                                "settled_at": payload["timestamp"],
                            },
                        ).raise_for_status()
                    if i >= 100:
                        samples.append(elapsed)
                    if len(samples) == 1000:
                        break
        finally:
            server.should_exit = True
            thread.join(timeout=10)

    print(f"{len(samples)} warm sequential requests, milliseconds")
    for q in (50, 95, 99, 100):
        print(f"p{q} = {np.percentile(samples, q):.3f}")
    print(f"Requests >= 25 ms = {sum(t >= 25 for t in samples)}")


if __name__ == "__main__":
    main()
