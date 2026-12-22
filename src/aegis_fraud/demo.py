"""Isolated synthetic scenarios for the browser. No access to the operational ledger."""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter_ns
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from .cases import attachment
from .features import LOCAL
from .ros import Export, dossier
from .schema import Identifier, Score, Settlement, Transfer
from .store import AsyncLedger

type Scenario = Literal["qr", "ato", "smishing", "ring", "challenge"]
RING = [
    ("V1", "A", 42000),
    ("V2", "A", 32700),
    ("A", "B", 32500),
    ("V3", "B", 12000),
    ("V4", "B", 15500),
    ("B", "OUT", 40500),
]


class Operation(BaseModel):
    transfer: Transfer
    score: Score
    elapsed_ms: float
    settled: bool
    replayed: bool = False


class Demo:
    def __init__(self, store: AsyncLedger) -> None:
        self.store = store
        self.clock = datetime(2026, 1, 1, 11, 0, tzinfo=LOCAL)
        self.lock = asyncio.Lock()
        self.recent: OrderedDict[str, Transfer] = OrderedDict()

    async def execute(self, tx: Transfer, retry: bool = False) -> Operation:
        start = perf_counter_ns()
        result = await self.store.score(tx)
        elapsed = (perf_counter_ns() - start) / 1e6
        if result.decision == "allow":
            await self.store.settle(
                Settlement(transaction_id=tx.transaction_id, settled_at=tx.timestamp)
            )
        return Operation(
            transfer=tx,
            score=result,
            elapsed_ms=round(elapsed, 3),
            settled=result.decision == "allow",
            replayed=retry,
        )

    async def run(self, scenario: Scenario) -> AsyncIterator[str]:
        async with self.lock:
            token = uuid4().hex[:10].upper()
            # Reserve a distinct event range even when an HTTP client disconnects.
            if self.clock.hour >= 20:
                self.clock = (self.clock + timedelta(days=1)).replace(hour=11, minute=0)
            base = self.clock
            self.clock += timedelta(minutes=40)
            steps = (
                RING
                if scenario == "ring"
                else [("CLIENT", "SHOP", 8000 + i * 300) for i in range(12)]
                + [
                    ("CLIENT", "SHOP", 8800)
                    if scenario == "qr"
                    else ("CLIENT", "NEW", 9200 if scenario == "challenge" else 475000)
                ]
            )
            for i, (source, target, amount) in enumerate(steps):
                at = base + timedelta(seconds=i * (20 if scenario == "ring" else 180))
                final = i == len(steps) - 1
                young = final and scenario == "smishing"
                tx = Transfer(
                    transaction_id=f"TX-{token}-{i + 1:02d}",
                    sender=f"{source}-{token}",
                    recipient=f"{target}-{token}",
                    device="new-phone" if final and scenario == "ato" else "usual-phone",
                    amount_minor=amount,
                    channel="qr",
                    timestamp=at,
                    recipient_created_at=base - timedelta(days=1 if young else 180),
                    available_balance_minor=10000 if final and scenario == "challenge" else 490000,
                )
                op = await self.execute(tx)
                if final or scenario == "ring":
                    self.recent[tx.transaction_id] = tx
                    if len(self.recent) > 512:
                        self.recent.popitem(last=False)
                    yield op.model_dump_json() + "\n"

    async def retry(self, txid: str) -> Operation:
        async with self.lock:
            if txid not in self.recent:
                raise HTTPException(404, "Simulation expired. Run the scenario again.")
            return await self.execute(self.recent[txid], retry=True)


def dashboard() -> APIRouter:
    router = APIRouter(prefix="/ui", include_in_schema=False)
    page = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")

    @router.get("", response_class=HTMLResponse)
    async def console() -> HTMLResponse:
        return HTMLResponse(
            page,
            headers={
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
                "Cache-Control": "no-store",
            },
        )

    @router.get("/example.csv")
    async def sample() -> Response:
        return Response(
            Path(__file__).with_name("example.csv").read_bytes(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="aegis-bolivia.csv"'},
        )

    @router.post("/demo/{scenario}")
    async def simulate(request: Request, scenario: Scenario) -> StreamingResponse:
        demo: Demo = request.app.state.demo
        return StreamingResponse(
            demo.run(scenario),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @router.post("/retry/{txid}")
    async def retry(request: Request, txid: str) -> Operation:
        demo: Demo = request.app.state.demo
        return await demo.retry(txid)

    @router.get("/cases/{txid}/sar")
    async def demo_sar(request: Request, txid: Identifier) -> Response:
        demo: Demo = request.app.state.demo
        return attachment(await demo.store.snapshot(lambda op: op.verified_case(txid)))

    @router.get("/cases/{txid}/ros")
    async def demo_ros(request: Request, txid: Identifier, format: Export = "html") -> Response:
        demo: Demo = request.app.state.demo
        return dossier(await demo.store.snapshot(lambda op: op.verified_case(txid)), format)

    return router
