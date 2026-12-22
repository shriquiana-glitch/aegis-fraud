"""Run with uv run uvicorn aegis_fraud.api:app."""

import asyncio
import gc
import logging
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from sqlalchemy.exc import SQLAlchemyError

from . import audit
from .cases import attachment
from .demo import Demo, dashboard
from .drift import Health
from .engine import DEFAULT_MODEL, Artifact, Engine
from .features import OutOfOrder
from .operations import BacklogFull, ExportPage, Operations, Receipt, Review, ReviewInput
from .postgres import PostgresLedger
from .roi import Assumptions, Impact, Simulator, read_batch
from .ros import Export, dossier
from .schema import (
    CaseReport,
    Identifier,
    Mode,
    PolicyUpdate,
    PolicyVersion,
    Score,
    Settlement,
    ShadowAlert,
    Transfer,
)
from .security import Access, Guard, secret
from .store import AsyncLedger, Conflict, Store, UnknownTransfer
from .webhook import Consumer, verify


def deployment_mode() -> Mode:
    value = os.getenv("AEGIS_MODE", "enforce")
    if value == "shadow":
        return "shadow"
    if value == "enforce":
        return "enforce"
    raise ValueError("AEGIS_MODE must be enforce or shadow")


def create_app(
    model_path: Path = DEFAULT_MODEL, db_path: Path | None = None, *, access: Access | None = None
) -> FastAPI:
    store: Store
    simulator: Simulator
    consumer: Consumer

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        nonlocal store, simulator, consumer
        config = access or Access.load()
        application.state.access = config
        mode = deployment_mode()
        dsn = secret("AEGIS_DATABASE_URL") if db_path is None else ""
        if dsn and config.demo:
            raise RuntimeError("Demo mode requires local SQLite")
        default = "artifacts/demo-v5.sqlite3" if config.demo else "artifacts/aegis-v5.sqlite3"
        if mode == "shadow":
            default = "artifacts/shadow-demo.sqlite3" if config.demo else "artifacts/shadow.sqlite3"
        path = db_path or Path(os.environ.get("AEGIS_DB", default))
        artifact = Artifact.load(model_path)
        simulator = Simulator(artifact)
        store = (
            await PostgresLedger.open(dsn, Engine(artifact, mode), config.tokens)
            if dsn
            else await AsyncLedger.open(path, Engine(artifact, mode), config.tokens)
        )
        try:
            with TemporaryDirectory(prefix="aegis-demo-") as folder:
                sandbox = await AsyncLedger.open(
                    Path(folder) / "demo.sqlite3", Engine(artifact), config.tokens
                )
                application.state.demo = Demo(sandbox)
                consumer = Consumer(store)
                # Collect startup allocations before entering the request loop.
                gc.collect()
                try:
                    async with consumer.active(bool(config.webhook)):
                        yield
                finally:
                    await sandbox.close()
        finally:
            await store.close()

    app = FastAPI(title="Aegis-Fraud", version="0.8.0", lifespan=lifespan)
    app.add_middleware(Guard)
    auth = Depends(APIKeyHeader(name="X-API-Key", auto_error=False))
    app.include_router(dashboard())

    @app.get("/healthz", include_in_schema=False)
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": "Invalid request fields"})

    @app.exception_handler(SQLAlchemyError)
    @app.exception_handler(sqlite3.Error)
    async def unavailable(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=503, content={"detail": "Ledger unavailable. Retry this ID."}
        )

    @app.get("/v1/policy", dependencies=[auth])
    async def read_policy() -> PolicyVersion:
        return await store.policy()

    @app.exception_handler(UnknownTransfer)
    async def missing(_: Request, exc: UnknownTransfer) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(_: Request, exc: Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(audit.IntegrityError)
    async def integrity_failure(_: Request, exc: audit.IntegrityError) -> JSONResponse:
        return JSONResponse(
            {
                "detail": "Event journal integrity check failed",
                "reason": exc.reason,
                "first_invalid_seq": exc.seq,
            },
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/v1/audit/verify", dependencies=[auth])
    async def verify_ledger(
        response: Response,
        checkpoint_seq: int | None = Query(None, ge=1, le=2**63 - 1),
        checkpoint_hash: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"),
    ) -> audit.Verification:
        """Verify a consistent event snapshot, optionally against an off-site checkpoint."""
        if (checkpoint_seq is None) != (checkpoint_hash is None):
            raise HTTPException(422, "Supply the checkpoint sequence and hash together")
        pin = (checkpoint_seq, checkpoint_hash) if checkpoint_seq and checkpoint_hash else None
        result = await store.snapshot(lambda op: audit.verify(op.db, op.tokens, pin))
        if not result.valid:
            logging.getLogger(__name__).error(
                "audit_failure reason=%s seq=%s", result.reason, result.first_invalid_seq
            )
        response.headers["Cache-Control"] = "no-store"
        return result

    @app.get("/v1/model/health", dependencies=[auth])
    async def health_report(response: Response) -> Health:
        response.headers["Cache-Control"] = "no-store"
        report = await store.snapshot(Operations.health)
        if report.alerts:
            logging.getLogger(__name__).warning(
                "psi_alert model=%s n=%d metrics=%s threshold=%s",
                report.model_version,
                report.sample_size,
                report.alerts,
                report.threshold,
            )
        return report

    @app.get("/v1/cases/export", dependencies=[auth])
    async def export_cases(
        request: Request,
        response: Response,
        after: int = Query(0, ge=0, le=2**63 - 1),
        limit: int = Query(25, ge=1, le=100),
        snapshot: int | None = Query(None, ge=0, le=2**63 - 1),
    ) -> ExportPage:
        if request.state.role not in ("analyst", "demo"):
            raise HTTPException(403, "Analyst credential required")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Disposition"] = 'attachment; filename="closed-cases.json"'
        return await store.snapshot(lambda op: op.export(after, limit, snapshot))

    def review_store(request: Request) -> Store:
        if request.state.role not in ("analyst", "demo"):
            raise HTTPException(403, "Analyst credential required")
        if request.scope["route"].path.startswith("/ui/"):
            demo: Demo = request.app.state.demo
            return demo.store
        return store

    @app.get("/v1/cases/{transaction_id}/review", dependencies=[auth])
    @app.get("/ui/cases/{transaction_id}/review", include_in_schema=False)
    async def read_review(
        transaction_id: Identifier, request: Request, response: Response
    ) -> Review | None:
        response.headers["Cache-Control"] = "no-store"
        actor = request.state.analyst
        return await review_store(request).operation(lambda op: op.review(transaction_id, actor))

    @app.post("/v1/cases/{transaction_id}/review", dependencies=[auth])
    @app.post("/ui/cases/{transaction_id}/review", include_in_schema=False)
    async def review(
        transaction_id: Identifier, change: ReviewInput, request: Request, response: Response
    ) -> Review:
        response.headers["Cache-Control"] = "no-store"
        actor = request.state.analyst
        result = await review_store(request).operation(
            lambda op: op.review(transaction_id, actor, change)
        )
        assert result is not None
        return result

    @app.post("/v1/events/webhook", status_code=202, dependencies=[auth])
    async def webhook(request: Request) -> Receipt:
        """Sign the Unix timestamp, a dot and the exact JSON transfer bytes with HMAC-SHA256."""
        transfer = await verify(request, request.app.state.access.webhook)
        try:
            receipt = await store.operation(lambda op: op.enqueue(transfer))
        except BacklogFull as exc:
            raise HTTPException(503, "Inbox full", headers={"Retry-After": "2"}) from exc
        consumer.wake.set()
        return receipt

    @app.get("/v1/events/{transaction_id}", dependencies=[auth])
    async def receipt(transaction_id: Identifier, response: Response) -> Receipt:
        response.headers["Cache-Control"] = "no-store"
        return await store.operation(lambda op: op.receipt(transaction_id))

    @app.post(
        "/v1/simulate/roi",
        dependencies=[auth],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "text/csv": {"schema": {"type": "string"}},
                    "application/json": {"schema": {"type": "array", "items": {"type": "object"}}},
                },
            }
        },
    )
    async def simulate_roi(
        request: Request, response: Response, assumptions: Annotated[Assumptions, Query()]
    ) -> Impact:
        """Replay a chronological labeled CSV or JSON array against an isolated history."""
        mime, payload = await read_batch(request)
        policy = await store.policy()
        response.headers["Cache-Control"] = "no-store"
        return await asyncio.to_thread(simulator.run, mime, payload, policy, assumptions)

    @app.get("/v1/shadow/alerts", dependencies=[auth])
    async def alerts(
        response: Response,
        after: int = Query(0, ge=0, le=2**63 - 1),
        limit: int = Query(50, ge=1, le=200),
    ) -> list[ShadowAlert]:
        """Read committed alerts after a journal sequence. References are HMAC tokens."""
        response.headers["Cache-Control"] = "no-store"
        return await store.alerts(after, limit)

    @app.put("/v1/policy", dependencies=[auth])
    async def write_policy(change: PolicyUpdate, request: Request) -> PolicyVersion:
        if request.state.role not in ("admin", "demo") or change.user != app.state.access.operator:
            raise HTTPException(403, "Policy operator required")
        try:
            return await store.policy(change)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post(
        "/v1/score",
        dependencies=[auth],
        responses={409: {"description": "Conflicting ID or late attempt"}},
    )
    async def score(transfer: Transfer) -> Score:
        """Score an attempt. Approval alone never moves funds."""
        try:
            return await store.score(transfer)
        except (Conflict, OutOfOrder) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(
        "/v1/settle",
        dependencies=[auth],
        responses={
            409: {"description": "Conflict or blocked transfer"},
            404: {"description": "Unknown transaction"},
        },
    )
    async def settle(event: Settlement, request: Request) -> Settlement:
        """Record confirmation from a trusted settlement feed exactly once."""
        if event.step_up_reference and request.state.role not in ("verifier", "demo"):
            raise HTTPException(403, "Trusted step-up verifier required")
        if request.state.role == "verifier" and not event.step_up_reference:
            raise HTTPException(403, "Step-up reference required")
        try:
            return await store.settle(event)
        except UnknownTransfer as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (Conflict, OutOfOrder) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get(
        "/v1/cases/{transaction_id}/sar",
        dependencies=[auth],
        response_model=CaseReport,
        responses={404: {"description": "Unknown transfer"}},
    )
    async def sar(transaction_id: Identifier) -> Response:
        """Download an investigation snapshot as of the original decision."""
        return attachment(await store.snapshot(lambda op: op.verified_case(transaction_id)))

    @app.get(
        "/v1/cases/{transaction_id}/ros",
        dependencies=[auth],
        responses={200: {"content": {"text/html": {}, "application/json": {}}}},
    )
    async def ros(transaction_id: Identifier, format: Export = "json") -> Response:
        return dossier(await store.snapshot(lambda op: op.verified_case(transaction_id)), format)

    return app


app = create_app()
