# Aegis-Fraud

[![CI](https://github.com/shriquiana-glitch/aegis-fraud/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shriquiana-glitch/aegis-fraud/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](.python-version)
[![LightGBM](https://img.shields.io/badge/LightGBM-4.7.0-087F70)](uv.lock)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.168.4-009688?logo=fastapi&logoColor=white)](src/aegis_fraud/api.py)
[![Ruff](https://img.shields.io/badge/Lint%20%26%20format-Ruff-261230?logo=ruff)](pyproject.toml)
[![Mypy strict](https://img.shields.io/badge/mypy-strict-245777)](pyproject.toml)
[![License MIT](https://img.shields.io/badge/License-MIT-2868AC)](LICENSE)

**Real-time fraud scoring and scam ring investigation for bank and QR transfers.** Aegis-Fraud combines LightGBM, behavioral rules and a time-ordered NetworkX graph. An analyst can trace a transfer across accounts, inspect the model's strongest risk signals and verify that a retry preserves the original decision.

[Quickstart](#quickstart) · [Investigation console](#investigation-console) · [Architecture](#architecture) · [Model evaluation](#model-evaluation) · [Concurrent load test](#concurrent-load-test) · [API contract](#api-contract)

![Spanish-language Aegis-Fraud console showing four simulated victims, two mule accounts and a blocked cash-out](docs/dashboard.png)

## Quickstart

Install [uv](https://docs.astral.sh/uv/) and use Python 3.12. The repository pins the interpreter series and locks runtime and development dependencies.

```sh
git clone https://github.com/shriquiana-glitch/aegis-fraud.git
cd aegis-fraud
uv sync --locked
uv run aegis-train
uv run uvicorn aegis_fraud.api:app --host 127.0.0.1 --port 8000 --workers 1
```

Open **[the investigation console](http://127.0.0.1:8000/ui)** or [Swagger UI](http://127.0.0.1:8000/docs). The local console includes its HTML, CSS, JavaScript and SVG assets. It needs no Node.js, CDN or external API.

Training creates `artifacts/model.json` and `artifacts/metrics.json`. Startup checks the feature schema. Retrain when upgrading from Phase 1. Load trusted model artifacts only. On Windows, a slow workspace drive can be avoided for dependency installation by setting `$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:TEMP 'aegis-fraud-312'` in PowerShell before running uv.

## Investigation console

The Spanish interface opens a synthetic multi-hop case. Choose a graph edge or a table row to see its decision, score, threshold, matched rules, positive TreeSHAP contributions and server-side scoring latency. Zoom with the graph controls and drag to pan. Solid lines represent settled transfers. Dashed lines identify blocked attempts and never become financial edges.

| One-click scenario | What to inspect |
| --- | --- |
| Normal QR payment | A familiar merchant and a payment close to the account's historical median |
| Account takeover | A previously unseen device and a sharp amount increase |
| Smishing | The usual phone, a young recipient and a request for almost the full available balance |
| Multi-hop ring | Four victims, two intermediaries and a proposed cash-out across three hops |
| Idempotent retry | Replay the selected ID and compare the persisted decision without posting funds twice |

The server scores each scenario with the loaded model. It streams newline-delimited JSON from `POST /ui/demo/{scenario}` and confirms allowed payments in a separate, temporary SQLite ledger. The browser displays events in sequence. The individual scenarios build 12 profile payments before showing the target transfer. The console's timer includes scoring and persistence and excludes HTTP transport and settlement. Retry uses the most recent 512 displayed demo transactions per process. Restarting clears the demo ledger. Run one worker for the console.

## Architecture

```mermaid
flowchart LR
    subgraph Training
        G[Seeded synthetic transfers] --> T[Chronological replay]
        T --> M[LightGBM and threshold]
    end
    subgraph Service
        S[POST /v1/score] --> L{Stored decision?}
        L -->|Yes| R[Return original score]
        L -->|No| F[Behavior and velocity features]
        F --> X[LightGBM and TreeSHAP]
        M --> X
        F --> P[Policy rules]
        X --> D[Allow or block]
        P --> D
        D --> J[(SQLite event journal)]
        C[POST /v1/settle] --> A{Approved and unsettled?}
        A -->|Yes| B[Atomic debit and credit]
        B --> J
        J -->|Settlements only| N[NetworkX temporal graph]
        N --> F
        J -->|Attempts| V[Velocity counters]
        V --> F
    end
    U[GET /ui] --> Q[Scenario runner]
    Q --> I[Same scoring engine with isolated demo ledger]
    M --> I
    I -->|NDJSON| U
```

### Decision policy

The engine blocks an attempt if any rule matches or the LightGBM score reaches the selected threshold. The score is uncalibrated. TreeSHAP contributions are reported in log-odds and describe model evidence. Rules are reported separately.

| Rule | Blocking condition |
| --- | --- |
| `velocity` | Fourth or later outgoing attempt in two minutes |
| `device_amount` | At least five settled samples, unseen device and at least six times the median amount |
| `rapid_forwarding` | Outgoing request after credits from three or more distinct senders within ten minutes |
| `fan_out` | Third or later distinct destination after a recent credit |
| `multi_hop` | Three ordered hops through four distinct accounts within ten minutes, each forwarding 20–125% of the preceding amount |

The last 30 settled outgoing transfers define amount, device and local-hour profiles. Sender-payee relationships span all observed settlements. Payee age, first payment and ten-minute drain add context for victim-authorized transfers. The graph retains repeated edges with individual settlement times. Blocked attempts affect velocity counters only. Matching amounts and timing cannot establish fund provenance.

## Model evaluation

Seed 42 generated **61,256 synthetic attempts** over 40 days. The first 28 days trained the model, the next four selected the threshold and the final eight provided 12,250 test attempts. Phase 2 adds account-age and balance context, then replays validation and test streams with settlements only after approval. Phase 3 keeps the Phase 2 model and policy.

| Held-out metric | Phase 1 | Phase 2 |
| --- | ---: | ---: |
| Hybrid precision | 77.98% | **86.49%** |
| Hybrid recall | **76.61%** | 74.85% |
| Smishing recall | 59.52% | **70.24%** |
| Account takeover recall | 89.09% | 87.27% |
| Mule forwarding recall | 100.00% | 65.63% |
| Model PR-AUC, trapezoidal | 0.8328 | **0.8924** |
| False positives | 37 | **20** |
| False negatives | **40** | 43 |

**Why did overall recall fall?** Phase 1 counted blocked transfers as incoming edges. In Phase 2 only two of the 32 scripted mule forwarding attempts still had three or more distinct settled sources. Both were blocked. The simulator still generates downstream attempts after upstream funding is stopped. These results measure classification on synthetic attempts. Real-world loss prevention remains unvalidated.

Read the [Phase 1 baseline](docs/phase-1.md) and [Phase 2 evaluation and settlement audit](docs/phase-2.md).

## Concurrent load test

![Latency percentiles and scoring throughput for one, two, four and eight concurrent clients](docs/benchmark.png)

| Clients | P50 ms | P95 ms | P99 ms | Requests/s | Requests ≥ 25 ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 4.019 | 6.968 | 9.011 | 214.37 | 0 |
| 2 | 7.039 | 10.176 | 11.895 | 259.43 | 4 |
| 4 | 14.774 | 16.982 | **20.995** | **267.62** | 1 |
| 8 | 30.767 | 36.513 | **42.065** | 255.10 | 995 |

The local P99 target of 25 ms held for one, two and four clients. Eight clients exceeded it, with lower throughput than four. The single SQLite writer serializes decisions. Further profiling is needed to quantify queueing, inference and disk costs separately.

```sh
uv run python benchmarks/load_test.py --clients 1 2 4 8 --requests 1000 --warmup 100 --seed 2026
```

Each run uses one Uvicorn process, persistent HTTP connections, a fresh on-disk SQLite database with WAL and full synchronization, and a barrier after warm-up. Each client issues its next request after receiving the previous response. The counts are totals per concurrency level. All attempts have unique IDs and share an event time so concurrent scheduling cannot cause late-event rejection. The script verifies response IDs and persisted counts, then writes [the raw summary](docs/benchmark.json) and PNG. Use `--output artifacts/benchmarks` to keep the reference files unchanged.

These Windows loopback measurements include HTTP and score persistence. They exclude TLS, settlement and wide-area network latency. For a separate sequential run that confirms approvals between measurements, execute `uv run python benchmarks/loopback.py`. Performance depends on the host, disk and workload.

## API contract

`POST /v1/score` accepts opaque identifiers, an offset-aware timestamp, a channel of `qr` or `bank`, and a positive integer amount in BOB centavos. The business clock is UTC−04:00. Recipient creation time and the pre-transfer available balance are optional upstream inputs.

```json
{
  "transaction_id": "tx-001",
  "sender": "user-7",
  "recipient": "shop-2",
  "amount_minor": 12550,
  "channel": "qr",
  "device": "mobile-1",
  "timestamp": "2025-01-12T13:45:00-04:00",
  "recipient_created_at": "2024-02-03T09:00:00-04:00",
  "available_balance_minor": 160000
}
```

After an `allow` decision and external confirmation, send the original ID to `POST /v1/settle`.

```json
{"transaction_id":"tx-001","settled_at":"2025-01-12T13:45:05-04:00"}
```

- Supply a globally chronological event stream. Equal timestamps follow commit order. Exact retries return the original result even after model replacement.
- Changed payloads, late events and settling blocked transfers return 409. Unknown settlements return 404. Invalid input returns 422. After a lost response or a 503, retry the same fields and ID.
- Set `AEGIS_DB` to change the default `artifacts/aegis.sqlite3` path. A dedicated worker executes complete transactions using `BEGIN IMMEDIATE`. The journal and both settlement deltas commit atomically. Startup rebuilds state from committed events.

## Verification

```sh
uv run ruff format --check .
uv run ruff check .
uv run mypy --strict
uv run pytest
uv run pytest -m tcp
```

[CI](.github/workflows/ci.yml) runs linting, formatting, static typing, tests and training. Tests cover graph ordering, feature boundaries, model parity, transaction rollback, retries across two live servers, restarts and console isolation.

## Operating boundaries

This portfolio project uses synthetic data. It does not initiate payments or enforce available funds. The ledger tracks net settled movement. Keep the service on loopback with trusted inputs. A public rollout would require authentication, authorization, access controls for the demo, data protection, operational monitoring, retention and recovery plans. Account history and the journal grow over time. Representative validation, calibration and bank-specific decision costs are prerequisites for live use.

## License

[MIT](LICENSE) © 2026 Ana Shriqui
