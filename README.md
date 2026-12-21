# Aegis-Fraud

An explainable transfer risk engine for synthetic bank and QR payments. Phase 2 combines LightGBM, behavioral profiles, a temporal NetworkX graph and an asynchronous SQLite ledger. The API scores attempts and records settlement confirmations. It does not initiate payments.

[Phase 2 evaluation](docs/phase-2.md) · [Phase 1 baseline](docs/phase-1.md) · [Build log #2](docs/linkedin-02.md)

## Run locally

Use Python 3.12+ and uv. The Phase 1 model has a different feature schema. Retrain before starting this version.

```sh
uv sync --locked
uv run aegis-train
uv run uvicorn aegis_fraud.api:app --host 127.0.0.1 --port 8000
```

On Windows with a slow repository drive, optionally run this PowerShell command before syncing to put the virtual environment on the system drive.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:TEMP 'aegis-fraud-312'
```

Training writes the native booster and threshold to `artifacts/model.json` and the evaluation to `artifacts/metrics.json`. Only load trusted models. Set `AEGIS_DB` to select a local SQLite file. The default is `artifacts/aegis.sqlite3`. Retraining does not reset that ledger. Use a fresh database path for an independent simulation.

## Try the API

Open [Swagger UI](http://127.0.0.1:8000/docs). Submit a request to `POST /v1/score`.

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

- Amounts and available balances are positive integers in BOB centavos. The business clock is UTC−04:00. Channels are `bank` and `qr`. Identifiers accept 1–64 ASCII letters, digits, underscores or hyphens.
- Recipient creation time and the pre-transfer sender balance are optional trusted upstream fields. Missing values use an unknown marker. The balance snapshot is an input feature and never overwrites the ledger.
- A rule match or model score at or above the threshold blocks the attempt. The response includes all triggered rules, up to three positive TreeSHAP contributions in log-odds, the uncalibrated model score, threshold and model version.

Only after an `allow` decision and confirmation from the settlement system, call `POST /v1/settle`.

```json
{
  "transaction_id": "tx-001",
  "settled_at": "2025-01-12T13:45:05-04:00"
}
```

### State and retry semantics

| Event | Attempt counters | Payment history and graph | Net movement |
| --- | --- | --- | --- |
| New blocked or allowed request | Increment once | Unchanged | None |
| First confirmed settlement after approval | Unchanged | Record once | Debit and credit once |
| Exact retry of either event | Unchanged | Unchanged | None |

Pass globally nondecreasing, offset-aware event times. Equal timestamps follow database commit order. Retries use the original payload, including the original context or settlement timestamp. A duplicate score returns the stored decision even after a model change. Changed fields, late events and attempts to settle a block return 409. An unknown settlement returns 404. Invalid input returns 422. On a 503 or lost response, retry the same ID and fields.

SQLite uses WAL, full synchronization and a unique transaction ID per event kind. Each async API instance delegates complete transactions to one dedicated worker. A writer takes `BEGIN IMMEDIATE`, applies any unseen committed events, evaluates the request and commits before responding. Settlement and both account deltas share one transaction. The balances table holds net settled movements since the ledger began. External opening balances, overdraft checks and payment execution belong to the upstream bank.

## Signals

- The last 30 settled outgoing payments define typical amounts, device familiarity and local hours. An hour is unusual when at least ten samples exist and none is within two hours on a circular clock. The sender-payee relationship spans all observed settlements.
- A payee younger than seven days, a first payment, an amount spike and ten-minute drain inform the model. Drain is recent settled outflow plus the proposed amount, divided by recent settled outflow plus the current pre-transfer balance.
- Attempt-only velocity counts up to 30 recent requests per sender. A separate payee counter counts distinct senders among the last 100 attempts within ten minutes. These counters include blocks and never imply money movement.
- Settled transfers form a directed multigraph with a ten-minute window open at the left edge. The current request is evaluated as a prospective final edge. Repeated payments preserve their own timestamps.

| Rule | Blocking condition |
| --- | --- |
| `velocity` | Fourth outgoing attempt in two minutes or later |
| `device_amount` | At least five settled samples, unseen device and at least six times the median |
| `rapid_forwarding` | Outgoing request following settled credits from three or more distinct sources |
| `fan_out` | Third or later distinct destination after a recent credit, including this request |
| `multi_hop` | Three ordered hops through four different accounts. Each downstream amount is 20–125% of the previous amount |

Graph matches are risk indicators. Temporal proximity and compatible amounts cannot prove fund provenance.

## Verify

```sh
uv run ruff format --check .
uv run ruff check .
uv run mypy --strict
uv run pytest
uv run pytest -m tcp
uv run python benchmarks/loopback.py
```

Tests use isolated databases. The loopback benchmark requires a trained model. It uses a temporary on-disk database and measures scoring while confirming approvals in separate calls.

## Deployment boundaries

This is a local portfolio prototype. Use synthetic opaque IDs and trusted callers. Public deployment requires authentication and authorization for both feeds, data protection, rate limits, representative validation and operational monitoring. SQLite serializes writers on one host. Startup replays the journal, and account profiles, historical pairs and the journal grow with usage. Plan snapshots, retention and late-event handling before scaling. The self-contained `/ui` simulator remains planned for Phase 3.
