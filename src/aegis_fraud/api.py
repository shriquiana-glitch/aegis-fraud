"""Run with uv run uvicorn aegis_fraud.api:app."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException

from .engine import DEFAULT_MODEL, Artifact, Conflict, Engine
from .features import OutOfOrder
from .schema import Score, Transfer


def create_app(model_path: Path = DEFAULT_MODEL) -> FastAPI:
    engine: Engine

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal engine
        engine = Engine(Artifact.load(model_path))
        yield

    app = FastAPI(title="Aegis-Fraud", version="0.1.0", lifespan=lifespan)

    @app.post("/v1/score", responses={409: {"description": "Conflicting ID or late attempt"}})
    def score(transfer: Transfer) -> Score:
        """Score one transfer attempt from a trusted chronological stream."""
        try:
            return engine.score(transfer)
        except (Conflict, OutOfOrder) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app


app = create_app()
