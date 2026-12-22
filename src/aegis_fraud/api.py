"""Run with uv run uvicorn aegis_fraud.api:app."""

import gc
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from sqlalchemy.exc import SQLAlchemyError

from .cases import attachment
from .demo import Demo, dashboard
from .engine import DEFAULT_MODEL, Artifact, Engine
from .features import OutOfOrder
from .postgres import PostgresLedger
from .ros import Export, dossier
from .schema import CaseReport, Identifier, PolicyUpdate, PolicyVersion, Score, Settlement, Transfer
from .security import Access, Guard, secret
from .store import AsyncLedger, Conflict, Store, UnknownTransfer


def create_app(
    model_path: Path = DEFAULT_MODEL, db_path: Path | None = None, *, access: Access | None = None
) -> FastAPI:
    store: Store

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        nonlocal store
        config = access or Access.load()
        application.state.access = config
        dsn = secret("AEGIS_DATABASE_URL") if db_path is None else ""
        if dsn and config.demo:
            raise RuntimeError("Demo mode requires local SQLite")
        default = "artifacts/demo-v5.sqlite3" if config.demo else "artifacts/aegis-v5.sqlite3"
        path = db_path or Path(os.environ.get("AEGIS_DB", default))
        artifact = Artifact.load(model_path)
        store = (
            await PostgresLedger.open(dsn, Engine(artifact), config.tokens)
            if dsn
            else await AsyncLedger.open(path, Engine(artifact), config.tokens)
        )
        try:
            with TemporaryDirectory(prefix="aegis-demo-") as folder:
                sandbox = await AsyncLedger.open(
                    Path(folder) / "demo.sqlite3", Engine(artifact), config.tokens
                )
                application.state.demo = Demo(sandbox)
                # Collect startup allocations before entering the request loop.
                gc.collect()
                try:
                    yield
                finally:
                    await sandbox.close()
        finally:
            await store.close()

    app = FastAPI(title="Aegis-Fraud", version="0.5.0", lifespan=lifespan)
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
        return attachment(await store.case(transaction_id))

    @app.get(
        "/v1/cases/{transaction_id}/ros",
        dependencies=[auth],
        responses={200: {"content": {"text/html": {}, "application/json": {}}}},
    )
    async def ros(transaction_id: Identifier, format: Export = "json") -> Response:
        return dossier(await store.case(transaction_id), format)

    return app


app = create_app()
