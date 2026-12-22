"""Closed-loop TCP scoring benchmark with fresh on-disk storage per client count."""

import argparse
import json
import platform
import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from http.client import HTTPConnection
from pathlib import Path
from secrets import token_bytes, token_hex
from tempfile import TemporaryDirectory

import numpy as np
import uvicorn

from aegis_fraud.api import create_app
from aegis_fraud.engine import DEFAULT_MODEL, Artifact
from aegis_fraud.security import Access, Tokens
from aegis_fraud.synthetic import START, generate

BENCHMARK_KEY = token_hex(32)


@dataclass(frozen=True)
class Result:
    clients: int
    requests: int
    p50: float
    p95: float
    p99: float
    rps: float
    over_budget: int


@contextmanager
def server(db: Path, model: Path) -> Iterator[int]:
    config = uvicorn.Config(
        create_app(
            model,
            db,
            access=Access(
                Tokens(token_bytes(32)), {"service": BENCHMARK_KEY.encode()}, False, "benchmark"
            ),
        ),
        log_level="error",
        access_log=False,
    )
    app = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        thread = threading.Thread(target=app.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not app.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("Uvicorn startup failed. Train the model first.")
                time.sleep(0.01)
            yield port
        finally:
            app.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("Uvicorn did not stop")


def measure(port: int, clients: int, requests: int, warmup: int, seed: int) -> Result:
    if not 1 <= clients <= min(requests, warmup):
        raise ValueError("Each client requires at least one warm-up and measured request")
    # One event time avoids out-of-order rejections due to concurrent socket scheduling.
    events = generate(seed=seed, days=1, daily=max(1500, requests + warmup), phase3_workload=True)
    bodies = []
    for _ in range(requests + warmup):
        tx = next(events).transfer.model_copy(
            update={"timestamp": START.replace(hour=23, minute=59, second=59)}
        )
        bodies.append(tx.model_dump_json().encode())
    start_ns = 0

    def begin() -> None:
        nonlocal start_ns
        start_ns = time.perf_counter_ns()

    barrier = threading.Barrier(clients, action=begin, timeout=60)

    def worker(index: int) -> tuple[list[float], int]:
        connection = HTTPConnection("127.0.0.1", port, timeout=15)
        samples = []

        def send(body: bytes) -> float:
            before = time.perf_counter_ns()
            connection.request(
                "POST",
                "/v1/score",
                body,
                {"Content-Type": "application/json", "X-API-Key": BENCHMARK_KEY},
            )
            response = connection.getresponse()
            data = response.read()
            elapsed = (time.perf_counter_ns() - before) / 1e6
            if (
                response.status != 200
                or json.loads(data)["transaction_id"] != json.loads(body)["transaction_id"]
            ):
                raise RuntimeError(f"Invalid response {response.status}: {data[:200]!r}")
            return elapsed

        try:
            for i in range(index, warmup, clients):
                send(bodies[i])
            barrier.wait()
            for i in range(warmup + index, len(bodies), clients):
                samples.append(send(bodies[i]))
            return samples, time.perf_counter_ns()
        except BaseException:
            barrier.abort()
            raise
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=clients) as pool:
        runs = list(pool.map(worker, range(clients)))
    seconds = (max(end for _, end in runs) - start_ns) / 1e9
    latencies = [value for samples, _ in runs for value in samples]
    p50, p95, p99 = np.percentile(latencies, [50, 95, 99])
    return Result(
        clients,
        requests,
        round(float(p50), 3),
        round(float(p95), 3),
        round(float(p99), 3),
        round(requests / seconds, 2),
        sum(t >= 25 for t in latencies),
    )


def chart(rows: list[Result], path: Path) -> None:
    from matplotlib import pyplot as plt

    navy = "#12253e"
    muted = "#536780"
    fig, axes = plt.subplots(
        1, 2, figsize=(12.8, 5.45), dpi=150, gridspec_kw={"width_ratios": [1.5, 1]}
    )
    fig.subplots_adjust(left=0.075, right=0.965, top=0.715, bottom=0.205, wspace=0.22)
    fig.text(
        0.05,
        0.88,
        "Concurrent scoring   /   Authenticated API",
        size=22,
        weight="bold",
        color=navy,
    )
    fig.text(
        0.05,
        0.813,
        f"POST /v1/score   /   {rows[0].requests:,} measured requests per run"
        "   /   SQLite WAL, full synchronization",
        size=11,
        color=muted,
    )
    x = np.arange(len(rows))
    source = Path(__file__).resolve().parents[1] / "docs" / "benchmark.json"
    old = {r["clients"]: Result(**r) for r in json.loads(source.read_text())["results"]}
    compare = all(r.clients in old and old[r.clients].requests == r.requests for r in rows)
    for ax, title in zip(axes, ["P99 latency (ms)", "Throughput (requests/s)"], strict=True):
        ax.spines[:].set_visible(False)
        ax.grid(axis="y", color="#e0e8f2", linewidth=0.9)
        ax.set_axisbelow(True)
        ax.set_xticks(x, [str(r.clients) for r in rows])
        ax.set_xlabel("Concurrent clients", color=muted, labelpad=8)
        ax.tick_params(colors=muted, length=0, pad=8)
        ax.set_title(title, loc="left", color=navy, weight="bold", pad=12)
    left, right = axes
    series = [("Phase 5", "#07887e", rows, 0.19 if compare else 0.0)]
    if compare:
        series.insert(0, ("Phase 4", "#536ea2", [old[r.clients] for r in rows], -0.19))
    for label, color, run, offset in series:
        left.plot(x, [r.p99 for r in run], marker="o", color=color, lw=2.5, label=label)
        left.annotate(
            f"{run[-1].p99:.3f}",
            (x[-1], run[-1].p99),
            xytext=(-4, 9),
            textcoords="offset points",
            ha="right",
            weight="bold",
            color=color,
        )
        bars = right.bar(x + offset, [r.rps for r in run], width=0.35, color=color)
        right.bar_label(bars, fmt="%.0f", padding=5, color=navy, weight="bold", fontsize=9)
    left.axhline(25, ls="--", lw=1.3, color=muted, label="25 ms target")
    left.set_ylim(0, max(25, max(r.p99 for _, _, run, _ in series for r in run)) * 1.16)
    left.legend(loc="upper left", bbox_to_anchor=(0, -0.24), ncol=4, frameon=False, fontsize=9)
    right.set_ylim(0, max(r.rps for _, _, run, _ in series for r in run) * 1.2)
    fig.text(0.966, 0.045, "AEGIS-FRAUD    /    LOCAL BENCHMARK", ha="right", size=9, color=muted)
    fig.savefig(path, facecolor="white")
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, nargs="+", default=[1, 2, 4, 8])
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--warmup", type=int, default=100)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--output", type=Path, default=Path("artifacts/benchmark"))
    args = parser.parse_args()
    rows = []
    model = Artifact.load(DEFAULT_MODEL)
    for count in args.clients:
        with TemporaryDirectory() as temp:
            db = Path(temp) / "load.sqlite3"
            with server(db, DEFAULT_MODEL) as port:
                row = measure(port, count, args.requests, args.warmup, args.seed)
            conn = sqlite3.connect(db)
            try:
                saved = conn.execute("SELECT COUNT(*) FROM events WHERE kind='score'").fetchone()[0]
                if saved != args.warmup + args.requests:
                    raise RuntimeError("Unexpected persisted score count")
            finally:
                conn.close()
            print(row, flush=True)
            rows.append(row)
    args.output.mkdir(exist_ok=True, parents=True)
    report = {
        "model": model.version,
        "python": platform.python_version(),
        "platform": platform.system(),
        "sqlite": sqlite3.sqlite_version,
        "seed": args.seed,
        "warmup": args.warmup,
        "results": [asdict(row) for row in rows],
    }
    (args.output / "benchmark.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf8"
    )
    chart(rows, args.output / "benchmark.png")


if __name__ == "__main__":
    main()
