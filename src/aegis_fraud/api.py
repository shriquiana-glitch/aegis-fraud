"""Run with uv run uvicorn aegis_fraud.api:app."""

import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .engine import DEFAULT_MODEL, Artifact, Engine
from .features import OutOfOrder
from .schema import Score, Settlement, Transfer
from .store import AsyncLedger, Conflict, UnknownTransfer


def create_app(model_path: Path = DEFAULT_MODEL, db_path: Path | None = None) -> FastAPI:
    store: AsyncLedger

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal store
        path = db_path or Path(os.environ.get("AEGIS_DB", "artifacts/aegis.sqlite3"))
        store = await AsyncLedger.open(path, Engine(Artifact.load(model_path)))
        try:
            yield
        finally:
            await store.close()

    app = FastAPI(title="Aegis-Fraud", version="0.2.0", lifespan=lifespan)

    @app.exception_handler(sqlite3.Error)
    async def unavailable(_: Request, exc: sqlite3.Error) -> JSONResponse:
        return JSONResponse(
            status_code=503, content={"detail": "Ledger unavailable. Retry this ID."}
        )

    @app.post("/v1/score", responses={409: {"description": "Conflicting ID or late attempt"}})
    async def score(transfer: Transfer) -> Score:
        """Score an attempt. Approval alone never moves funds."""
        try:
            return await store.score(transfer)
        except (Conflict, OutOfOrder) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(
        "/v1/settle",
        responses={
            409: {"description": "Conflict or blocked transfer"},
            404: {"description": "Unknown transaction"},
        },
    )
    async def settle(event: Settlement) -> Settlement:
        """Record confirmation from a trusted settlement feed exactly once."""
        try:
            return await store.settle(event)
        except UnknownTransfer as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (Conflict, OutOfOrder) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app


app = create_app()
