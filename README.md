# Aegis-Fraud

[![CI](https://github.com/shriquiana-glitch/aegis-fraud/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shriquiana-glitch/aegis-fraud/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](.python-version)
[![LightGBM](https://img.shields.io/badge/LightGBM-4.7.0-087F70)](uv.lock)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.168.4-009688?logo=fastapi&logoColor=white)](src/aegis_fraud/api.py)
[![Ruff](https://img.shields.io/badge/Lint%20%26%20format-Ruff-261230?logo=ruff)](pyproject.toml)
[![Mypy strict](https://img.shields.io/badge/mypy-strict-245777)](pyproject.toml)
[![License MIT](https://img.shields.io/badge/License-MIT-2868AC)](LICENSE)

**A private pilot for banks, credit unions and payment processors in Bolivia and Latin America.** Aegis-Fraud combines LightGBM, behavioral rules and a time-ordered NetworkX graph. An analyst can trace a transfer across accounts, inspect the model's strongest risk signals and verify that a retry preserves the original decision.

[Quickstart](#quickstart) · [Analyst governance](#analyst-decisions-and-model-governance) · [PSI](#psi-monitoring) · [Signed events](#signed-legacy-event-feed) · [Bolivia and shadow mode](#bolivia-qr-intelligence-and-shadow-mode) · [ROI simulator](#financial-impact-simulator) · [Bank integration](#bank-integration-and-on-premise-deployment) · [Sample ROS](docs/ros-demo.pdf) · [Investigation console](#investigation-console) · [Architecture](#architecture) · [Model evaluation](#model-evaluation) · [Concurrent load test](#concurrent-load-test) · [API contract](#api-contract)

![Spanish-language Aegis-Fraud console showing four simulated victims, two mule accounts and a blocked cash-out](docs/dashboard.png)

## Quickstart

Install [uv](https://docs.astral.sh/uv/) and use Python 3.12. The repository pins the interpreter series and locks runtime and development dependencies.

```sh
git clone https://github.com/shriquiana-glitch/aegis-fraud.git
cd aegis-fraud
uv sync --locked
uv run aegis-train
uv run --locked aegis-demo
```

The demo binds only to loopback. It uses temporary, isolated SQLite databases and a fresh random HMAC key. It discards all demo data on shutdown. Open **[the investigation console](http://127.0.0.1:8000/ui)** or [Swagger UI](http://127.0.0.1:8000/docs). The local console includes its HTML, CSS, JavaScript and SVG assets. It needs no Node.js, CDN or external API.

Use a fresh environment or stop an older demo before upgrading its installed executable. Training creates `artifacts/model.json` and `artifacts/metrics.json`. Startup checks the feature schema. Retrain when upgrading from an earlier phase. Phase 4 adds three model inputs. Load trusted model artifacts only. On Windows, a slow workspace drive can be avoided for dependency installation by setting `$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:TEMP 'aegis-fraud-312'` in PowerShell before running uv.

## Mobile payment integrity and audit evidence

Phase 8 accepts four optional fields on `POST /v1/score`, the signed feed and replay. Older clients can omit all four. Omitted or null flags mean unknown. Send JSON booleans from a trusted bank service. Establish the authenticity of device signals and payment instructions upstream. Aegis does not inspect an APK, scan a QR image or collect raw IP addresses.

| Field | Interpretation when present | Effect |
| --- | --- | --- |
| `accessibility_overlay_active` | Bank telemetry detected a suspicious overlay during authorization. Accessibility settings alone do not qualify. | Block when true |
| `qr_payload_mismatch` | The scanned QR data disagrees with independently verified payment details | Block when true |
| `is_new_ip_country` | The bank detected a new country of connection | Challenge when true unless a block takes priority |
| `department` | Beni, Chuquisaca, Cochabamba, La Paz, Oruro, Pando, Potosí, Santa Cruz or Tarija | Investigation context only |

These rules leave the LightGBM probability unchanged. Shadow mode preserves the recommendation and records an alert while returning `allow`. Keep telemetry identical on retries. To test a suspected QR substitution, submit a new transfer in a disposable pilot.

```sh
curl -fsS -H "X-API-Key: $AEGIS_API_KEY" -H 'Content-Type: application/json' \
  -d '{"transaction_id":"qr-008","sender":"A8","recipient":"B8","device":"D8","amount_minor":1500,"channel":"qr","timestamp":"2026-12-22T11:00:00-04:00","department":"La Paz","qr_payload_mismatch":true}' \
  http://127.0.0.1:8000/v1/score
curl -fsS -H "X-API-Key: $AEGIS_API_KEY" http://127.0.0.1:8000/v1/audit/verify
curl -fsS -H "X-API-Key: $AEGIS_API_KEY" -o ROS-qr-008.json http://127.0.0.1:8000/v1/cases/qr-008/ros
```

### Verifying the journal

**Revisión y modelo → Integridad del diario** checks the operational ledger. Console simulations use an isolated database. The [verifier](src/aegis_fraud/audit.py) walks a consistent SQL snapshot in sequence order. Each score and settlement commits its `prev_hash`, `record_hash` and an HMAC-authenticated high-water mark in the same transaction. Retries create no links. The first link starts with 64 zeroes. SHA-256 covers the compact UTF-8 JSON array `["aegis-event-v1", prev_hash, seq, txid, kind, transfer, result, features]` using the exact stored strings and JSON null for absent evidence.

* Check **`valid`** even on HTTP 200. The response includes `verified_records`, `head_hash` and, on failure, `reason` and the first invalid sequence when known. Preserve evidence and investigate before resuming operations. ROS, SAR and closed-case exports verify the entire journal in their read snapshot and return 409 on failure.
* Archive each successful nonempty checkpoint (sequence and hash) independently in write-protected storage. Supply both values on later checks with `?checkpoint_seq=...&checkpoint_hash=...`. The local seal detects tail deletion. Restoring an entire earlier database with its valid seal requires an external checkpoint to detect rollback. Protect `AEGIS_HASH_SALT` separately from the database.
* The chain covers events and their linked feature snapshots. Separate policy, model, balance, review and inbox tables need independent controls. Startup replays the journal. Live writes check the head, tail and new links. Schedule full verification to catch changes to older rows. Full scans and exports cost O(number of events). Restrict and rate-limit these routes at the bank gateway.
* **Upgrade** by stopping old writers, taking a verified backup and reconciling existing data first. Startup backfills recognized pre-chain ledgers under the write lock, using the same mode and salt. `migrated_through` identifies the last backfilled sequence. Integrity assurance starts at cutover. Archive the first checkpoint before accepting traffic.

### Preliminary ROS and Bolivian regulatory scope

The [Spanish sample](docs/ros-demo.pdf) illustrates the internal review workflow. The printable HTML and JSON include the suggested classification, a provisional geographic scope, department, telemetry, the score event's two hashes and a confidentiality notice. A new IP country alone cannot establish cross-border activity. The compliance officer must assess the facts, validate any proposed predicate offense and decide whether to submit through the authorized confidential channel. The system sends nothing to the UIF.

* [ASFI Circular 885/2025](https://www.asfi.gob.bo/sites/default/files/2025-10/Bolet%C3%ADn%2069%20-%20septiembre%202025.pdf#page=3) concerns the formation and operation of financial technology companies. The hash chain is an engineering control. Applicability depends on the institution.
* Consult the [UIF regulatory register](https://www.uif.gob.bo/index.php/normativa-externa/) for the applicable sector and CARONTE V2 manual. For financial intermediaries review the [2026 EIF instructions, RA 16/2026](https://www.uif.gob.bo/wp-content/uploads/2026/03/INSTRUCTIVO-EIF-R.A.-No.-16-1.pdf#page=9), [RA 50/2026](https://www.uif.gob.bo/wp-content/uploads/2026/06/R.A.50.2026-f-con-anexos-y-firma-colores.pdf) and subsequent amendments before relying on older RA 42/2022 materials.
* The [UIF ROS guide for financial intermediaries](https://www.uif.gob.bo/wp-content/uploads/2025/09/Formulario-ROS-y-Guia-EIF.pdf#page=12) informs the geography and preliminary classification fields. The internal fraud label is a hypothesis. [Article 185 bis](https://gacetaoficialdebolivia.gob.bo/normas/verGratis_gob/168724) concerns laundering illicit proceeds. Assess potential fraud separately under [Article 335](https://obs.organojudicial.gob.bo/wp-content/anexos/archivos/normativa/e0abc5c64b992ee58de451af9c9acde8.pdf). The dossier provides no regulatory certification or automatic CARONTE filing.

## Analyst decisions and model governance

Open **Revisión y modelo** on [the console](http://127.0.0.1:8000/ui). **Caso simulado** is a disposable practice workflow. **Consultar banco** retrieves an operational case using its original transaction ID. Analysts see the amount, recommendation, model score, ROS link, notes and current revision. The image below uses deliberately concentrated synthetic payments to demonstrate an alert.

![Spanish analyst console with a closed review and two PSI alerts on synthetic data](docs/governance.png)

### Review and supervised feedback

Authenticate with a dedicated analyst key. The server binds each credential to a named alias, rejects a caller-supplied identity and stores a pseudonymous analyst token. An analyst can investigate and annotate cases. Payment authorization and policy administration require separate credentials. The disposable loopback demo uses a local demonstration identity.

```sh
curl --fail -H "X-API-Key: $AEGIS_ANALYST_KEY" \
  http://127.0.0.1:8000/v1/cases/tx-001/review

curl --fail -H "X-API-Key: $AEGIS_ANALYST_KEY" -H 'Content-Type: application/json' \
  -d '{"status":"under_review","notes":"Awaiting independent confirmation","expected_revision":0}' \
  http://127.0.0.1:8000/v1/cases/tx-001/review
```

A scored case initially returns JSON `null` at revision zero. An unknown ID returns 404. Every change appends a timestamped revision in Bolivia time. Supply the last read revision when editing or reopening a case. Conflicting edits return 409. An identical retry of the current verdict by the same analyst returns the existing record. Notes are required, capped at 2,000 characters and encrypted at rest using AES-GCM with a purpose-specific key. Keep personal data and credentials out of notes.

| Current status | Review state | SQL view `gold_labels` |
| --- | --- | --- |
| `under_review` | Pending or reopened | Excluded |
| `confirmed_fraud` | Closed | Positive label (1) |
| `false_positive` | Closed | Negative label (0) |

The view joins the latest closed verdict to its original decision-time feature vector in `Features._fields` order. It excludes notes, pending cases and demonstration data from the operational training set. Historical decisions, balances and graph edges stay unchanged. Review selection bias, label quality and chronological holdouts before approving retraining. The service never deploys a model from analyst feedback automatically.

**Bulk export** uses `GET /v1/cases/export?limit=25&after=0` with the analyst credential. The JSON attachment includes closed verdicts, decrypted notes, pseudonymous identifiers, policy, features, TreeSHAP and the decision-time settlement subgraph. Keep the returned `snapshot` on subsequent calls, set `after` to `next_after` and stop when it is null. Each page contains up to 100 cases. A new snapshot reflects corrections and reopened cases. Store exports only in approved locations.

### PSI monitoring

`GET /v1/model/health` compares BOB amounts and LightGBM probabilities from the active model within the latest 1,000 operational scoring events against [43,964 chronological training rows](docs/metrics-phase7.json). Training freezes decile cuts and counts before validation or testing contributes any observations to the baseline. Tied values share a bin. Retries, settlements, console scenarios and ROI replays contribute no observations. Older artifacts return `baseline_missing`. Train a new artifact with `uv run --locked aegis-train` to enable monitoring. An empty window returns `no_data`.

For training proportions p and recent proportions q, PSI is the sum of (q − p) × ln(q / p) across bins. Both histograms use a proportion floor of 0.000001 and renormalization. The endpoint returns bin boundaries, counts, sample sizes, model version and metric-level alerts. Each poll with **PSI ≥ 0.20** on either metric returns `status=alert` and emits a `psi_alert` warning. Schedule polling at the bank gateway. Check sample size, seasonal effects and input quality before escalating. PSI measures distribution changes. Assess actual predictive performance separately using verified outcomes.

The 0.20 threshold is the pilot's governance policy. The [Federal Reserve's SR 26-2](https://www.federalreserve.gov/supervisionreg/srletters/sr2602.htm) superseded SR 11-7 on April 17, 2026. The guidance describes risk-based monitoring. This implementation makes no claim of regulatory certification or a mandatory PSI cutoff in Bolivia.

### Signed legacy event feed

Use `POST /v1/events/webhook` with the service key and an independent `AEGIS_WEBHOOK_SECRET`. Send one score-compatible JSON transfer per request (maximum 16 KiB). The signature covers the ASCII Unix timestamp in seconds, one period and the exact body bytes. The signature header uses lowercase hex with the `sha256=` prefix. Duplicate signature or timestamp headers and clock skew over 300 seconds are rejected. Configure the bank sender to sign each retry with a fresh timestamp and preserve the transaction ID.

```python
import hmac
import os
import time
from pathlib import Path

import httpx

body = Path("transfer.json").read_bytes()
stamp = str(int(time.time()))
signature = hmac.digest(
    os.environ["AEGIS_WEBHOOK_SECRET"].encode(),
    stamp.encode() + b"." + body,
    "sha256",
).hex()
response = httpx.post(
    "http://127.0.0.1:8000/v1/events/webhook",
    content=body,
    headers={
        "Content-Type": "application/json",
        "X-API-Key": os.environ["AEGIS_API_KEY"],
        "X-Aegis-Timestamp": stamp,
        "X-Aegis-Signature": "sha256=" + signature,
    },
    timeout=5,
)
print(response.raise_for_status().json())
```

HTTP 202 acknowledges durable admission to a pseudonymous SQL inbox. The background consumer handles up to 16 pending attempts per transaction and resumes committed work after restarts. Scoring and receipt updates commit together. Identical deliveries reuse the receipt. Changed fields for an existing ID return 409. A full inbox (10,000 pending) returns 503 with `Retry-After`. Without a signing secret delivery is disabled.

Poll `GET /v1/events/{transaction_id}` for `pending`, `scored`, `late` or `conflict`. Inspect the SAR for a scored event. Reconcile terminal exceptions with the upstream system. The webhook never posts funds. Keep events in order across all feeds and wait for scoring before forwarding settlements or later synchronous operations. Use the synchronous scoring route for decisions required before authorization.

## Bolivia QR intelligence and shadow mode

A bank can mirror payments before deciding whether to introduce a customer challenge. This pilot models the [interoperable QR context described by Banco Central de Bolivia](https://www.bcb.gob.bo/?q=node%2F232777). Amounts use integer BOB centavos. Event timestamps carry offsets and the rules use Bolivia time (UTC−4). Currency, calendar windows and bank-supplied limits are explicit inputs for local validation. These are pilot hypotheses. They imply no ASFI mandate, certified limits or official benefit payment schedule.

| Signal | Evidence at decision time |
| --- | --- |
| `qr_baiting` | QR for 90–100% of the usual daily limit to an account under seven days old, at 22:00–05:59 or on a weekend. Send `daily_limit_minor` per account or configure `qr_daily_limit_bob` as a fallback. Without either limit the signal stays off. |
| `threshold_probing` | Three consecutive attempts for the same sender and device within `probing_window_seconds` (default 600). Each amount at least doubles, the final amount reaches both eight times the first and Bs 500. Bs 50 → 200 → 1,800 qualifies. Unsettled attempts count. |
| `payday_drain` | First payment to a recipient under seven days old with at least 65% ten-minute balance drain during a calendar window. Requires recipient age and available balance. |

`bolivia.calendar` reports days 14–16, the final three days of the month, configured December `aguinaldo_days` (default 15–20) and bank-provided ISO `bonus_dates` (empty by default). Calendar membership alone never changes the action. A signal in `bolivia.signals` raises an otherwise allowed transaction to `challenge`. Existing blocks retain priority. The rules leave LightGBM probabilities and TreeSHAP explanations unchanged.

Set **`AEGIS_MODE=shadow`** before startup with a dedicated ledger. Mirror events off the payment path. Keep the bank's own controls in charge of authorization. Every successful score returns `decision: "allow"` and records the counterfactual `recommendation` with its policy version. Each recommended challenge or block creates one internal alert in the same SQL transaction. Poll `GET /v1/shadow/alerts?after=0&limit=50` using the last sequence as the next cursor. A retry creates no additional alert. Submit only actual bank postings to `/v1/settle` without a step-up reference in shadow. The graph never assumes that an approval posted.

The default is **`enforce`**. Startup rejects an unknown mode or a ledger bound to the other mode. See [mode isolation and rollout](docs/on-premise.md) before deploying a pilot.

## Financial impact simulator

Open **Impacto financiero** in [the console](http://127.0.0.1:8000/ui). The first visit runs a [20-row synthetic CSV](src/aegis_fraud/example.csv). Change effectiveness and costs or select a pseudonymous labeled extract and press **Calcular impacto**. The replay uses a fresh in-memory history and one snapshot of the active policy, even on an enforcing server. It writes no scores, settlements or alerts to the operational ledger.

![Spanish financial simulator showing estimated protection, costs and customer friction](docs/shadow-replay.png)

```sh
curl --fail -H "X-API-Key: $AEGIS_API_KEY" -H 'Content-Type: text/csv' \
  --data-binary @src/aegis_fraud/example.csv \
  'http://127.0.0.1:8000/v1/simulate/roi?challenge_effectiveness=0.50&fixed_cost_bob=100'
```

Send raw UTF-8 CSV or an `application/json` array. Each row follows the score contract with two required labels, `is_fraud` and `settled` (booleans, CSV also accepts 0/1). IDs must be unique and event times nondecreasing. Equal timestamps follow file order. Each historical posting enters the graph immediately after its row is scored. Actual posting delays and the downstream effects of stopping a transfer are outside this simulation. Limits are 2 MiB, 5,000 rows and one active replay per process.

| Output | Interpretation and default assumptions |
| --- | --- |
| `flagged_fraud_bob` | Fraudulent attempts recommended for intervention, including attempts that never settled |
| `protected_bob` | Gross exposure on **settled** fraud recommended for blocking or verification. Each qualifying transfer counts once. |
| `estimated_avoided_bob` | Block exposure × `block_effectiveness` (1) plus challenge exposure × `challenge_effectiveness` (0.50) |
| `estimated_cost_bob` | `fixed_cost_bob` (100) + every challenge × `challenge_cost_bob` (0.50) + each false block × `false_block_cost_bob` (10) |
| `net_savings_bob`, `roi_pct` | Avoided amount less cost, then 100 × net / cost. ROI is null when costs are zero. Monetary outputs are two-decimal strings. |
| Customer friction | Distinct senders with a legitimate challenge or false block divided by distinct senders with legitimate payments. Groups can overlap. Transaction rates use all legitimate rows. Missing denominators yield null. |
| `mean_response_ms` | Mean per-row time for tokenization, features, rules, inference, explanations and attempt tracking. Excludes parsing, posting, database and HTTP transport. |

With the default model, policy and example, 12 payments were allowed, 4 challenged and 4 blocked in simulation. The 10 labeled frauds included **Bs 882** in recommended blocks and **Bs 4,620** in challenges on settled payments. Gross exposure was **Bs 5,502**, estimated avoided loss **Bs 3,192**, cost **Bs 102** and estimated net **Bs 3,090**. One of nine legitimate senders would face verification and none would face a block. This deliberately fraud-heavy example demonstrates arithmetic. Estimate incremental savings on representative bank data after accounting for existing controls, recoveries and linked transfers that could count the same funds more than once.

### Adaptive stress tests

Run `uv run python -m benchmarks.resilience` after training to regenerate [the synthetic stress report](docs/resilience.json). The report assumes every historical payment posted and separates explicit structuring matches from hybrid interventions.

| Scenario | Attempts | Smurfing matches | Challenge or block |
| --- | ---: | ---: | ---: |
| Near the per-payment ceiling | 6 | 2 | 5 |
| Just below the aggregate | 5 | 0 | 3 |
| Crossing the aggregate | 6 | 1 | 4 |
| Two-minute spacing | 8 | 4 | 6 |
| Three-minute spacing | 8 | 0 | 6 |
| Varied amounts | 6 | 0 | 0 |
| Legitimate group collection | 5 | 1 | 4 |

The hybrid engine intervened in five of six synthetic fraud campaigns. It missed the varied-amount campaign and flagged four legitimate group payments. These small diagnostic cases expose both missed fraud and friction. [Phase 6 chronological evaluation](docs/metrics-phase6.json) reproduces Phase 5 on 12,570 rows with **zero** matches for the new local signals. The fixture exercises all three signals separately. Validate lift and false positives on labeled local history before enabling enforcement.

## Bank integration and on-premise deployment

In enforcement mode the service returns a lowercase `decision` and keeps the original result for every idempotent retry. The bank owns money movement and customer authentication.

| Action | Default condition, evaluated in order | Integrator response |
| --- | --- | --- |
| `block` | Any blocking rule or score ≥ 0.45 | Reject the payment. Settlement is forbidden. |
| `challenge` | Score ≥ 0.35 below the block threshold, or a known device, first payment to the destination and at least 80% balance drain, or a local review signal | Hold for biometrics or OTP. Only the trusted verification service can confirm successful posting with a unique proof reference. |
| `allow` | Remaining attempts | Confirm posting through the settlement feed. |

**Evaluation on the same 12,570 chronological test cases.** The Phase 4 model and block threshold remain fixed. The simulation assumes each challenge passes to preserve the original settlement history. [Phase 5 action counts](docs/metrics-phase5.json) measure intervention coverage. Fraud prevented depends on the bank's verification process.

| Cohort | Allow | Challenge | Block | Block or challenge |
| --- | ---: | ---: | ---: | ---: |
| Smishing | 25 | 9 | 50 | 70.24% |
| Account takeover | 4 | 2 | 49 | 92.73% |
| Structured deposits | 17 | 9 | 144 | 90.00% |
| Mule forwarding | 0 | 0 | 30 | 100.00% |
| Legitimate | 11,934 | 266 | 31 | 2.43% |

Smishing coverage rose from **50/84 (59.52%) to 59/84 (70.24%)**. False blocks stayed at **31/12,231 (0.25%)**. A further **266/12,231 (2.17%)** legitimate attempts required customer verification. Measure completion, abandonment and losses during a controlled shadow pilot before choosing operational thresholds.

### Private deployment

Use the [on-premise guide](docs/on-premise.md) for installation, service credentials, a policy change example, compliance review and recovery. For a fresh pilot with Docker Compose v2 on Linux, run

```sh
python3 deploy/init_secrets.py
docker compose up -d --build --wait
curl -fsS -H "X-API-Key: $(cat secrets/api_key)" http://127.0.0.1:8000/v1/policy
```

The [multi-stage image](Dockerfile) runs as UID 10001. [Compose](docker-compose.yml) mounts the application filesystem read-only, drops Linux capabilities and keeps PostgreSQL off host ports. Set `AEGIS_DATABASE_URL` for SQLAlchemy with asyncpg or use local SQLite. All replicas must share the same policy ledger, HMAC secret and approved model. Run one process for interactive demos.

### Integration and compliance controls

| Endpoint | Required credential | Behavior |
| --- | --- | --- |
| `POST /v1/events/webhook` | Service + signed request | Queue an attempt for asynchronous scoring |
| `GET /v1/events/{transaction_id}` | Service | Read delivery status |
| `GET /v1/model/health` | Service or analyst | Read PSI, baseline sizes and alerts |
| `GET /v1/audit/verify` | Service or analyst | Check the event chain and optionally pin an independent checkpoint |
| `GET /v1/cases/{transaction_id}/review` | Analyst | Read the current verdict, revision and notes |
| `POST /v1/cases/{transaction_id}/review` | Analyst | Append a verdict with an audit note |
| `GET /v1/cases/export` | Analyst | Download a snapshot page of closed cases |
| `POST /v1/simulate/roi` | Service | Replay labeled CSV or JSON with a policy snapshot |
| `GET /v1/shadow/alerts` | Service | Read tokenized alerts by sequence |
| `POST /v1/score` | Service | Returns the decision, policy version, model score and applicable reasons |
| `POST /v1/settle` | Service or dedicated verifier | Atomically records an approval or an attested challenge and updates both balances once |
| `GET /v1/policy` | Service or admin | Reads the active revision |
| `PUT /v1/policy` | Admin | Replaces thresholds, velocity settings and structuring limits with a version check and audit |
| `GET /v1/cases/{transaction_id}/ros` | Service or analyst | Spanish JSON by default. Use `?format=html` to print or save as PDF. |
| `GET /v1/cases/{transaction_id}/sar` | Service or analyst | Original decision, policy snapshot, model features and connected settlements |

The normal server requires `X-API-Key` on every route except `/healthz`. Provision independent `AEGIS_API_KEY`, `AEGIS_ADMIN_KEY`, `AEGIS_STEP_UP_KEY` and `AEGIS_HASH_SALT` secrets. Keys are never embedded in browser code. Put the protected console behind an authenticated internal gateway that injects the authenticated analyst credential for reviews and the service credential for ROI simulation. For an unauthenticated presentation use the disposable local demo only.

Before persistence, HMAC-SHA256 replaces account, device, transaction, operator and proof identifiers with domain-separated tokens. Treat these linkable records and exported reports as sensitive. A mismatched HMAC secret or unmarked nonempty legacy database stops startup. New decisions use the latest committed policy. Previous scores and reports keep their original version. The `policy_audit` table records each policy, operator token, reason code and Bolivia timestamp (UTC−4).

The [sample Spanish dossier](docs/ros-demo.pdf) supports internal investigation. A compliance officer must review evidence and use the institution's authorized reporting process. No report is sent to the UIF.

## Investigation console

The Spanish interface opens a synthetic multi-hop case. Choose a graph edge or a table row to see its decision, score, threshold, matched rules and server-side scoring latency. Blocks and challenges include the strongest positive TreeSHAP contributions immediately. **Exportar Dossier ROS** opens an A4 print view in Spanish with a JSON download. Use **Descargar Expediente SAR (JSON)** to download the selected case with model evidence for any decision. Zoom with the graph controls and drag to pan. Solid lines represent settled transfers. Dashed lines show a blocked or challenged attempt. Only confirmed payments create financial edges.

| One-click scenario | What to inspect |
| --- | --- |
| Normal QR payment | A familiar merchant and a payment close to the account's historical median |
| Account takeover | A previously unseen device and a sharp amount increase |
| Smishing | The usual phone, a young recipient and a request for almost the full available balance |
| Multi-hop ring | Four victims, two intermediaries and a proposed cash-out across three hops |
| Additional verification | A familiar phone, a first-time payee and high balance drain trigger a challenge below the score band |
| Idempotent retry | Replay the selected ID and compare the persisted decision without posting funds twice |

The investigation sandbox always demonstrates enforcement using the loaded model and its initial policy. Operational policy writes affect the separate /v1 ledger. It streams newline-delimited JSON from `POST /ui/demo/{scenario}` and confirms allowed payments in a separate, temporary SQLite ledger. The browser displays events in sequence. The individual scenarios build 12 profile payments before showing the target transfer. The console's timer includes scoring and persistence and excludes HTTP transport and settlement. Retry uses the most recent 512 displayed demo transactions per process. Restarting clears the demo ledger. Run one worker for the console.

## Architecture

```mermaid
flowchart LR
    subgraph Training
        G[Seeded synthetic transfers] --> T[Chronological replay]
        T --> M[LightGBM and threshold]
    end
    subgraph Service
        WH[Signed webhook] --> IB[(SQL inbox)]
        IB -->|Background worker| L
        S[POST /v1/score] --> L{Stored decision?}
        L -->|Yes| R[Return original score]
        L -->|No| F[Behavior and velocity features]
        F --> X[Batched LightGBM and selective TreeSHAP]
        M --> X
        F --> P[Policy rules and Bolivia signals]
        X --> D[Allow, challenge or block]
        D -->|Shadow| O[Allow and record recommendation]
        O --> J
        D -->|Enforced challenge| VFY[Bank step-up and posting confirmation]
        VFY --> C
        P --> D
        D --> J[(Tokenized SQL event journal)]
        C[POST /v1/settle] --> A{Approved or verified and unsettled?}
        A -->|Yes| B[Atomic debit and credit]
        B --> J
        J -->|Settlements only| N[NetworkX temporal graph]
        N --> F
        J --> H[Decision-time features and model archive]
        H --> SAR[Export SAR or ROS]
        J -->|Prior settlements| SAR
        J -->|Attempts| V[Velocity counters]
        V --> F
        J --> PSI[Amount and score PSI]
        M -->|Training histograms| PSI
        SAR --> REV[Analyst review]
        REV --> GOLD[(Verified labels)]
        REV --> OUT[Closed case export]
    end
    U[GET /ui] --> Q[Scenario runner]
    U --> ROI[POST /v1/simulate/roi]
    ROI --> SIM[Isolated shadow replay]
    M --> SIM
    SIM --> K[BOB impact and customer friction]
    Q --> I[Same scoring engine with isolated demo ledger]
    M --> I
    I -->|NDJSON| U
```

### Decision policy

The engine recommends blocking an attempt if a blocking rule matches or the LightGBM score reaches the active block threshold. A challenge cannot override a block. The score is uncalibrated. TreeSHAP contributions are reported in log-odds and describe model evidence. Rules are reported separately.

| Rule | Default blocking condition |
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

For an `allow` recommendation, `/v1/score` returns an empty `top_model_factors` list. The export computes factors from the stored feature vector and archived LightGBM artifact, preserving the original score across restarts and model changes. Older decisions retain their recorded explanations. The browser downloads from `/ui/cases/{txid}/sar` using only the isolated demonstration database.

## Model evaluation

The following binary metrics count only hard blocks. The three-action evaluation above reports step-up referrals separately.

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

[Phase 5 authenticated scoring](docs/benchmark-phase5.json) used the same Phase 3 workload with API-key checks and HMAC tokenization. Under eight local clients P99 reached **25.115 ms** at **511.68 requests/s**, with 11 of 1,000 requests at or above 25 ms. The 25 ms target was missed by 0.115 ms in this run. At one, two and four clients P99 was 6.431, 10.475 and 13.200 ms. These are SQLite loopback observations. Benchmark the target PostgreSQL infrastructure before setting a service-level objective.

### Historical Phase 3 and 4 comparison

![P99 latency and scoring throughput across concurrency levels for Phases 3 and 4](docs/benchmark.png)

| Clients | Phase 3 P99 ms | Phase 4 P50 ms | Phase 4 P95 ms | Phase 4 P99 ms | Phase 3 RPS | Phase 4 RPS | Phase 4 requests ≥ 25 ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 9.011 | 3.078 | 6.564 | **8.386** | 214.37 | 256.48 | 3 |
| 2 | 11.895 | 6.079 | 9.487 | **10.699** | 259.43 | 301.94 | 0 |
| 4 | 20.995 | 9.372 | 12.426 | **16.441** | 267.62 | 416.55 | 4 |
| 8 | 42.065 | 13.325 | 16.155 | **17.874** | 255.10 | 598.63 | 0 |

All four P99 values were below 25 ms in the historical Phase 4 run. At eight clients P99 fell 57.5% and throughput reached 2.35 times the [Phase 3 rate](docs/benchmark-phase3.json). The driver preserves the Phase 3 input stream. During separate instrumented eight-client pilots, P99 varied from 18.276 to 37.277 ms after the final SQL changes. Capacity planning requires repeated runs on the deployment hardware.

Phase 4 indexes rolling medians, devices, local hours and time-ordered incoming and outgoing settlements in memory. One ledger worker groups up to 32 ready requests without a batching timer. Attempts update velocity in order, then LightGBM scores a matrix in one call. Phase 4 computed inline TreeSHAP for blocks. Current versions also explain challenges. The responses wait for one durable group commit. Uvicorn uses the native httptools parser. SQLite retains FULL synchronization and checkpoints automatically at 4,096 WAL pages.

```sh
uv run python benchmarks/load_test.py --clients 1 2 4 8 --requests 1000 --warmup 100 --seed 2026
```

Each run uses one Uvicorn process, persistent HTTP connections, a fresh on-disk SQLite database with WAL and full synchronization, and a barrier after warm-up. Each client issues its next request after receiving the previous response. The counts are totals per concurrency level. All attempts have unique IDs and share an event time so concurrent scheduling cannot cause late-event rejection. The script verifies response IDs and persisted counts, then writes JSON and PNG under `artifacts/benchmark/`. [Phase 4 raw data](docs/benchmark.json) remains available for comparison.

These Windows loopback measurements include HTTP and score persistence. They exclude TLS, settlement and wide-area network latency. For a separate sequential run that confirms approvals between measurements, execute `uv run python benchmarks/loopback.py`. Performance depends on the host, disk and workload.

## API contract

`POST /v1/score` accepts opaque identifiers, an offset-aware timestamp, a channel of `qr` or `bank`, and a positive integer amount in BOB centavos. The business clock is UTC−04:00. Recipient creation time and the pre-transfer available balance are optional upstream inputs.

```json
{
  "transaction_id": "tx-001",
  "sender": "user-7",
  "recipient": "shop-2",
  "amount_minor": 12550,
  "currency": "BOB",
  "daily_limit_minor": 200000,
  "channel": "qr",
  "device": "mobile-1",
  "timestamp": "2025-01-12T13:45:00-04:00",
  "recipient_created_at": "2024-02-03T09:00:00-04:00",
  "available_balance_minor": 160000
}
```

Download a case after scoring the example transfer.

```sh
curl --fail -H "X-API-Key: $AEGIS_API_KEY" --output SAR-tx-001.json http://127.0.0.1:8000/v1/cases/tx-001/sar
```

After an `allow` decision and external confirmation, send the original ID to `POST /v1/settle`.

```json
{"transaction_id":"tx-001","settled_at":"2025-01-12T13:45:05-04:00"}
```

- Supply a globally chronological event stream. Equal timestamps follow commit order. Exact retries return the original result even after model replacement.
- Changed payloads, late events and settling blocked transfers return 409. Unknown settlements return 404. Invalid input returns 422. After a lost response or a 503, retry the same fields and ID.
- SQLite uses `AEGIS_DB` (default `artifacts/aegis-v5.sqlite3`) with a dedicated worker and `BEGIN IMMEDIATE`. PostgreSQL serializes writers with a transaction-scoped advisory lock. The journal and both settlement deltas commit atomically. Startup rebuilds state from committed events. Each writer catches up with peer commits under the SQLite writer lock. Local updates remain private until commit. A failed write invalidates the projection for replay on the next transaction.

## Verification

```sh
uv run ruff format --check .
uv run ruff check .
uv run mypy --strict
uv run pytest
uv run pytest -m tcp
```

[CI](.github/workflows/ci.yml) checks the locked environment, Ruff, mypy, the SQLite and PostgreSQL TCP suites, training, load-test smoke and a Compose startup. For the PostgreSQL case locally, set `AEGIS_TEST_POSTGRES` to a fresh, empty, disposable test database URI. The test writes and reopens the ledger. Without this variable the PostgreSQL case is skipped.

## Operating boundaries

This MVP uses synthetic data and an uncalibrated model. The API records externally confirmed postings. Deployment requires institution-specific validation, access control, key custody, independent audit retention, verified transport, reconciliation, capacity testing and legal review. The journal, inbox, review history and account histories grow over time. An institution must define monitoring, retention and disaster recovery before handling real customer data.

## License

[MIT](LICENSE) © 2026 Ana Shriqui
