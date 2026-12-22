# On-premise pilot guide

## Trust boundaries

Deploy one isolated ledger and set of secrets per institution. The service expects an ordered event feed. Never forward untrusted client traffic directly to the API. Terminate HTTPS at a bank-controlled gateway, authenticate operators, authorize cases individually, rate limit and inject the appropriate service credential after removing any client-supplied key. Use mutual TLS between privileged services. Restrict access to the synthetic console and disable logging of sensitive paths, bodies and authentication headers. The [OWASP REST guidance](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html) explains why keys alone are insufficient for high-value operations.

| Credential | Allowed use |
| --- | --- |
| `AEGIS_API_KEY` | Score, settle ordinary approvals, read policy, investigate, run isolated replays, read shadow alerts and access the console |
| `AEGIS_ADMIN_KEY` | Read or replace policy only. Bind the operator alias with `AEGIS_ADMIN_USER` (default `risk_admin`) |
| `AEGIS_STEP_UP_KEY` | Confirm challenged transfers with a unique bank-issued reference only |
| `AEGIS_HASH_SALT` | Stable secret key for domain-separated HMAC-SHA256 tokens. Keep it independent of all service keys |

Each secret supports the corresponding `_FILE` variable. Configure one source per secret. Use at least 32 bytes of independent randomness per value, encoded as hex for API keys. The API requires the service key and HMAC secret at startup. Omitting the admin or verifier credential disables that capability. Demo mode accepts direct loopback requests only and disallows PostgreSQL and production credentials. Never set `AEGIS_LOCAL_DEMO=1` on a shared server. Use `uv run aegis-demo` for a disposable presentation with a random secret.

## Private installation

The [Compose stack](../docker-compose.yml) starts PostgreSQL 16 on a private network and binds the API only to 127.0.0.1:8000. The application image installs locked dependencies, trains the synthetic reference model during build, then runs as UID 10001 with a read-only root filesystem, dropped capabilities and temporary storage for simulations. Only the database receives the bootstrap password. Its [init script](../deploy/init.sql) creates a login without superuser privileges and a dedicated schema on first initialization. The application role owns its schema. For stricter segregation, administer schema migrations separately and forward audit records to an independent append-only store.

For a fresh **synthetic pilot** from the project root on Linux with Docker Compose v2, run

```sh
python3 deploy/init_secrets.py
docker compose config --quiet
docker compose up --build -d --wait
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS -H "X-API-Key: $(cat secrets/api_key)" http://127.0.0.1:8000/v1/policy
```

The generator refuses to overwrite an existing `secrets/` directory. Keep the private parent directory at mode 0700. The bind-mounted pilot files are readable by the different container UIDs. Replace these local files with the institution's secret delivery mechanism for deployment. The build context excludes artifacts, secrets and local databases. Mirror and scan base images, wheels and the built image in the institution's registry before installation in an isolated network. Approve and version the intended model independently before using real data.

`docker compose down` retains the named volume. Back up the database and escrow the HMAC secret separately. Test restoration into an isolated network. Changing a password file alone does not rotate an initialized database password. Plan coordinated key replacement and database migration with the bank. Startup rejects a mismatched tokenization secret or an unmarked nonempty legacy ledger. Keep Phase 4 databases offline and protected until migrated from an authorized source or disposed of under the applicable retention plan. There is no automatic conversion of plaintext history.

### Existing infrastructure

For an existing PostgreSQL database, set `AEGIS_DATABASE_URL` to `postgresql://aegis_app@db.internal:5432/aegis` and supply `AEGIS_PG_PASSWORD_FILE`. Provision the dedicated schema before starting the service. Require verified TLS for remote database connections. The Compose example is for a single private Docker host. One transaction-level advisory lock preserves global event order across replicas. The asyncpg driver uses SQLAlchemy's async engine. This design serializes writers. Load-test the intended database and failover topology separately.

Without a PostgreSQL URL, the service uses `AEGIS_DB` or `artifacts/aegis-v5.sqlite3` on the host. A standalone runtime container requires a writable /data volume owned by UID 10001 for SQLite. Supply the credentials above and start a host process with

```sh
uv run --locked uvicorn aegis_fraud.api:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
```

## Settlement contract

1. Submit an opaque transaction reference with the complete attempt. Store the action in the banking system. Retry identical requests with the same ID.
2. For `allow`, confirm the posted transfer through `POST /v1/settle` with the service key. For `block`, stop and review.
3. For `challenge`, hold the payment. The bank verifies the customer through its own authentication provider. Bind the proof to the transaction, amount, destination and expiry. Only the trusted verifier may attest success and confirm actual posting. On timeout or failure do not settle. The gateway checks the caller and reference uniqueness. It never receives or verifies a biometric sample or OTP itself.
4. An exact settlement retry is safe. A proof used for another operation or a conflicting timestamp returns 409. The original decision remains `challenge` for audit after confirmation.

```json
{
  "transaction_id": "tx-002",
  "settled_at": "2025-01-12T13:47:05-04:00",
  "step_up_reference": "proof_002_opaque"
}
```

## Policy change control

Fetch `GET /v1/policy`. Submit the full replacement to `PUT /v1/policy` with the admin key. Use the current version as `expected_version`. The single configured operator alias must match the credential. Reason codes are limited to `calibration`, `incident`, `pilot`, `review` and `rollback` to keep free text and personal data out of the audit. Keep details and individual approval records in the bank's change ticket.

```json
{
  "user": "risk_admin",
  "reason": "pilot",
  "expected_version": 1,
  "block_threshold": 0.45,
  "challenge_threshold": 0.35,
  "drain_threshold": 0.80,
  "velocity_window_seconds": 180,
  "velocity_limit": 4,
  "smurfing_max_bob": "250.00",
  "smurfing_total_bob": "500.00",
  "smurfing_min_senders": 5
}
```

The initial policy uses the trained block threshold, a 120-second velocity window and a challenge threshold capped at 0.35. Limits support 1–3,600 seconds and 2–31 attempts including the current request. Amount settings allow two decimal places. Omitted optional fields take their schema defaults. The trained model keeps its original feature windows. The live rules use the replacement limits. Each change appends a complete version, operator token, reason and UTC−04:00 timestamp to `policy_audit`. Concurrent changes using a stale version receive 409. Reload and review before retrying. To revert, submit an earlier configuration as a new revision with reason `rollback`. Retries and reports keep their original decision version.

## Privacy and compliance review

Account, device, transaction, operator and proof references are HMAC-tokenized before database writes. Equal account identifiers map to equal tokens across sender and recipient roles. Other namespaces use distinct prefixes. The API echoes the supplied transaction reference. Use opaque IDs throughout. Monetary amounts, event times, features and decisions remain available for investigation. Deterministic tokens allow linkage and still require protection. See the [pseudonymisation guidance](https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/data-sharing/anonymisation/pseudonymisation/) for terminology.

Export the Spanish dossier as JSON or printable HTML. The graph covers the ten minutes before the original decision. More than 60 accounts switches the drawing to a complete edge register. Keep exported files in an authorized case system, enforce retention and record access. The [Bolivian UIF](https://www.uif.gob.bo/index.php/otras-preguntas-frecuentes/) describes the institution's responsibility for the ROS. The generated document supports internal review only. The service neither classifies a case as legally reportable nor submits a filing. Validate current sector-specific reporting rules, procedures and forms with local compliance staff before use.

Before a live pilot, require customer-approved data handling, a controlled shadow evaluation, an independent security review, measured step-up pass and abandonment rates, disaster recovery exercises and an agreed incident and model rollback plan.

## Shadow rollout for Bolivia

For a new pilot, export `AEGIS_MODE=shadow` before starting Compose. Use a separate Compose project and PostgreSQL volume for each mode. Keep this setting consistent on every restart and replica. The default shadow SQLite path is `artifacts/shadow.sqlite3`. Explicit database paths and URLs must point to a dedicated ledger. A mode mismatch fails startup. Preserve the original ledger and HMAC key for investigations.

1. Mirror the trusted, ordered score and posting feed asynchronously. Keep the existing bank authorization and step-up controls active. A successful shadow score always allows. Handle HTTP errors and retries outside the customer path.
2. Supply customary QR limits per account in centavos. Use the existing versioned policy update to set a fallback in BOB and the bank's December and bonus payment calendar. Review the entire replacement policy first.
3. Poll `GET /v1/shadow/alerts?after=0&limit=50`. Store the last processed sequence as a checkpoint. Sequences may have gaps. The maximum page size is 200. Use the transaction token for correlation inside a trusted environment. Never expose the HMAC secret to the browser.
4. For labeled extracts use the [financial simulator](../README.md#financial-impact-simulator). Authorize file upload separately at the gateway, reject unexpected origins and disable request body logging and caching. Use pseudonymous identifiers and a representative observation period. Check rates by channel, institution, customer segment and calendar window.
5. Before enforcement, review missed cases, false interventions, assumptions and local obligations with the bank. Provision an independent enforcement ledger, validate its history and policy, then switch routing under change control. Shadow approvals cannot be promoted into enforcement decisions by changing a flag.
