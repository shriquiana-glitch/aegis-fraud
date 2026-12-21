# Aegis-Fraud

A phase 1 prototype for real-time banking and QR transfer risk scoring. A single FastAPI process combines LightGBM, velocity rules and a rolling NetworkX graph. All training examples are fictional. Use synthetic identifiers and a trusted local caller.

Read the [evaluation and latency results](docs/phase-1.md) and the [first build log](docs/linkedin-01.md).

## Run locally

Install uv and Python 3.12 or later. From the repository root run

```sh
uv sync --locked
uv run aegis-train
uv run uvicorn aegis_fraud.api:app --host 127.0.0.1 --port 8000 --workers 1
```

On Windows, if the repository sits on a slow drive, set the following variable in PowerShell before running the commands above to keep the virtual environment on the system drive.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:TEMP 'aegis-fraud-312'
```

Training writes a native LightGBM model and threshold to `artifacts/model.json` and an evaluation report to `artifacts/metrics.json`. The server checks feature names on startup and fails if the model is missing. Load trusted artifacts only. Restart the server after retraining.

Open [Swagger UI](http://127.0.0.1:8000/docs) or submit an attempt from a second terminal.

```sh
curl -X POST http://127.0.0.1:8000/v1/score -H "Content-Type: application/json" -d '{"transaction_id":"tx-001","sender":"user-7","recipient":"shop-2","amount_minor":12550,"channel":"qr","device":"mobile-1","timestamp":"2025-01-12T13:45:00-04:00"}'
```

### Input contract

- `amount_minor` is a positive integer in BOB centavos. For example, 12550 represents BOB 125.50. The prototype uses one currency and a fixed UTC−04:00 business clock.
- `channel` accepts `bank` and `qr`. Send opaque account, transaction and device tokens of 1–64 ASCII letters, digits, underscores or hyphens. Sender and recipient must differ.
- Supply an offset-aware ISO 8601 timestamp from a trusted source. All senders share a chronological stream. Equal timestamps follow processing order. A delayed event or reused ID with different fields returns HTTP 409. An exact retry within the last 10,000 IDs returns the original score without advancing state. Invalid bodies return HTTP 422.

### Decision policy

A transfer is blocked when the model score reaches the validation threshold or any rule fires. The API simulates a decision. It never moves funds. The response includes the transaction ID, decision, model version, model score, threshold, all triggered rules and up to three positive model factors in descending order. TreeSHAP contributions are additive in log-odds space. The model score is uncalibrated. The top factors describe the model's evidence and do not establish causality.

| Rule | Blocking condition |
| --- | --- |
| `velocity` | Fourth or later outgoing attempt within two minutes |
| `device_amount` | At least five prior attempts, unseen device and at least six times the recent median |
| `rapid_forwarding` | Outgoing attempt after at least three distinct accounts targeted the sender in ten minutes |

The feature history uses the last 30 attempts per sender and up to 50,000 recently active senders. Directed graph edges count earlier attempts in a ten-minute window, excluding its left boundary. Repeated edges from one sender count once toward fan-in. Blocked attempts contribute to the stream. A graph edge is evidence of intent only. Confirmed receipt and dispersal require settlement data.

## Reproduce the experiment

```sh
uv run aegis-train --seed 42 --days 40 --daily 1500
uv run ruff format --check .
uv run ruff check .
uv run mypy --strict
uv run pytest
uv run pytest -m tcp
uv run python benchmarks/loopback.py
```

The generator samples account-specific spending baselines, recurring payees, merchants, device changes, overnight activity, account takeover bursts, smishing victims and linked mule forwarding attempts. Legitimate collections can resemble a scam. Scenario labels and identifiers are excluded from the feature vector. Features are computed before recording the current attempt. Earlier activity carries over at split boundaries as it would in a continuous stream.

The first 28 days train the booster. The next four select a hybrid F1 threshold on a 0.01 grid, breaking ties toward a higher threshold. The last eight form the test set. Precision and recall are reported for both decision policies at the same threshold. Matrix rows are true classes and columns are predictions in the order legitimate, fraud. PR-AUC integrates the model precision-recall curve using trapezoids. Average precision is reported separately. Model results depend on the synthetic scenario distribution and may vary across platforms.

The TCP test binds Uvicorn to an ephemeral loopback port. The benchmark uses the full trained artifact, 100 warm-up requests and 1,000 sequential HTTP requests over a persistent connection. It includes JSON transport, feature extraction, inference and explanations. It excludes startup, TLS and concurrent clients.

## Roadmap and limits

1. **Phase 1** — Synthetic replay, model training, explainable scoring API, initial graph and rules, unit and live TCP tests.
2. **Phase 2** — Separate attempts from settled transfers, track multi-hop dispersal, add durable atomic state and test concurrent traffic.
3. **Phase 3** — Build the self-contained `/ui` simulator with live risk graphs and decision traces.

The current single-writer lock serializes requests. State disappears on restart and is local to one process. Graph storage scales with ten-minute traffic. A public deployment would require authenticated ingestion, time validation against a trusted clock, rate limits, monitoring and audit controls. A banking rollout also requires representative labeled data, calibration, cost-based thresholds and independent validation.
