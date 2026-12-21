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

Training creates `artifacts/model.json` and `artifacts/metrics.json`. Startup checks the feature schema. Retrain when upgrading from an earlier phase. Phase 4 adds three model inputs. Load trusted model artifacts only. On Windows, a slow workspace drive can be avoided for dependency installation by setting `$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:TEMP 'aegis-fraud-312'` in PowerShell before running uv.

## Investigation console

The Spanish interface opens a synthetic multi-hop case. Choose a graph edge or a table row to see its decision, score, threshold, matched rules and server-side scoring latency. Blocks include the strongest positive TreeSHAP contributions immediately. Use **Descargar Expediente SAR (JSON)** to download the selected case with model evidence for either decision. Zoom with the graph controls and drag to pan. Solid lines represent settled transfers. Dashed lines identify blocked attempts and never become financial edges.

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
        F --> X[Batched LightGBM and selective TreeSHAP]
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
        J --> H[Decision-time features and model archive]
        H --> SAR[GET case SAR]
        J -->|Prior settlements| SAR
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
| `smurfing` | At least five distinct senders and BOB 500 total over ten minutes including the candidate. Count only payments of at most BOB 250 within 20% of its amount. Previous legs must have settled. |

The last 30 settled outgoing transfers define amount, device and local-hour profiles. Sender-payee relationships span all observed settlements. Payee age, first payment and ten-minute drain add context for victim-authorized transfers. The graph retains repeated edges with individual settlement times. Blocked attempts affect velocity counters only. Matching amounts and timing cannot establish fund provenance.

### Investigation export

`GET /v1/cases/{transaction_id}/sar` downloads a JSON investigation record for an existing decision. The response includes the original transfer, score, threshold, model version, matched rules, up to three positive TreeSHAP factors, journal sequence and a directed list of connected settlements. Unknown IDs return 404. The report carries `Cache-Control: no-store`.

The graph includes both endpoint accounts and their weakly connected components in the ten minutes preceding the decision. The lower boundary is exclusive. The journal sequence excludes later settlements even when timestamps tie. Pending, blocked and unrelated transfers never appear as settled edges. This is evidence for analyst review. Regulatory filing, access authorization and retention controls remain with the operator.

For an approved request, `/v1/score` returns an empty `top_model_factors` list. The export computes factors from the stored feature vector and archived LightGBM artifact, preserving the original score across restarts and model changes. Older decisions retain their recorded explanations. The browser downloads from `/ui/cases/{txid}/sar` using only the isolated demonstration database.

## Model evaluation

Seed 42 covers 40 synthetic days. The first 28 days supply 43,964 completed historical payments. Four validation days with 6,268 attempts select a threshold of 0.45. The final eight days contain 12,570 scored attempts, including 339 positives. Validation and test replay settle only approvals. A collector or relay can forward at most its credited balance. The test replay suppressed 18 unfunded downstream legs before scoring. All 30 scored mule requests had settled credits.

The generator pairs similar small deposits with legitimate group collections of varied amounts. New features capture the distinct senders and total of comparable small payments and the proposed share of recent net credits. Scenario labels and simulator funding flags stay outside the model.

| Held-out metric | Phase 2 historical | Phase 2 on Phase 4 cases | Phase 4 |
| --- | ---: | ---: | ---: |
| Test attempts | 12,250 | 12,570 | 12,570 |
| Hybrid precision | 86.49% | 68.14% | **89.80%** |
| Hybrid recall | 74.85% | 41.00% | **80.53%** |
| Model PR-AUC, trapezoidal | 0.8924 | 0.6355 | **0.9028** |
| Smurfing recall | Unmeasured | 10.00% | 84.71% |
| Smishing recall | 70.24% | 67.86% | 59.52% |
| Account takeover recall | 87.27% | 87.27% | 89.09% |
| Mule forwarding recall | 65.63% | 56.67% | 100.00% |
| False positives | 20 | 65 | 31 |
| False negatives | 43 | 200 | 66 |

The historical test used a different fraud mix. For a paired comparison, the frozen Phase 2 model and rules scored the same 12,570 decisions using the original 16 features and threshold of 0.65. Phase 4 determined the shared settlement history. This shadow evaluation isolates decision differences on observed cases. A separate deployment of the older policy could produce a different sequence of transfers.

Phase 4 detected 144 of 170 structured transfers. **Smishing recall fell** to 50 of 84, compared with 57 in the paired baseline and 59 historically. The hybrid confusion matrix is `[[12200, 31], [66, 273]]` in TN, FP, FN, TP order. Model-only precision was 92.12% and recall was 79.35%. The synthetic generator and its thresholds require independent validation on representative data.

[Phase 1 baseline](docs/phase-1.md) · [Phase 2 evaluation](docs/phase-2.md) · [Phase 2 metrics](docs/metrics-phase2.json) · [Phase 4 metrics](docs/metrics-phase4.json) · [Paired comparison](docs/shadow-comparison.json)

To reproduce the paired results, train the current model with the Quickstart commands. From a checkout of commit `ba62021`, run `uv run aegis-train` with default settings. In the current checkout run `uv run python benchmarks/compare_models.py /path/to/phase2/artifacts/model.json`.

## Concurrent load test

![P99 latency and scoring throughput across concurrency levels for Phases 3 and 4](docs/benchmark.png)

| Clients | Phase 3 P99 ms | Phase 4 P50 ms | Phase 4 P95 ms | Phase 4 P99 ms | Phase 3 RPS | Phase 4 RPS | Phase 4 requests ≥ 25 ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 9.011 | 3.078 | 6.564 | **8.386** | 214.37 | 256.48 | 3 |
| 2 | 11.895 | 6.079 | 9.487 | **10.699** | 259.43 | 301.94 | 0 |
| 4 | 20.995 | 9.372 | 12.426 | **16.441** | 267.62 | 416.55 | 4 |
| 8 | 42.065 | 13.325 | 16.155 | **17.874** | 255.10 | 598.63 | 0 |

All four P99 values were below 25 ms in this run. At eight clients P99 fell 57.5% and throughput reached 2.35 times the [Phase 3 rate](docs/benchmark-phase3.json). The driver preserves the Phase 3 input stream. During separate instrumented eight-client pilots, P99 varied from 18.276 to 37.277 ms after the final SQL changes. Capacity planning requires repeated runs on the deployment hardware.

Phase 4 indexes rolling medians, devices, local hours and time-ordered incoming and outgoing settlements in memory. One ledger worker groups up to 32 ready requests without a batching timer. Attempts update velocity in order, then LightGBM scores a matrix in one call. Only blocks need inline TreeSHAP. The responses wait for one durable group commit. Uvicorn uses the native httptools parser. SQLite retains FULL synchronization and checkpoints automatically at 4,096 WAL pages.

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

Download a case after scoring the example transfer.

```sh
curl --fail --output SAR-tx-001.json http://127.0.0.1:8000/v1/cases/tx-001/sar
```

After an `allow` decision and external confirmation, send the original ID to `POST /v1/settle`.

```json
{"transaction_id":"tx-001","settled_at":"2025-01-12T13:45:05-04:00"}
```

- Supply a globally chronological event stream. Equal timestamps follow commit order. Exact retries return the original result even after model replacement.
- Changed payloads, late events and settling blocked transfers return 409. Unknown settlements return 404. Invalid input returns 422. After a lost response or a 503, retry the same fields and ID.
- Set `AEGIS_DB` to change the default `artifacts/aegis.sqlite3` path. A dedicated worker executes complete transactions using `BEGIN IMMEDIATE`. The journal and both settlement deltas commit atomically. Startup rebuilds state from committed events. Each writer catches up with peer commits under the SQLite writer lock. Local updates remain private until commit. A failed write invalidates the projection for replay on the next transaction.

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
