"""Authenticate exact legacy event bytes and drain committed deliveries in order."""

import asyncio
import hmac
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import HTTPException, Request
from pydantic import ValidationError

from .operations import Operations
from .schema import Transfer
from .store import Store

LOG = logging.getLogger(__name__)


async def verify(request: Request, secret: bytes) -> Transfer:
    if not secret:
        raise HTTPException(503, "Webhook ingestion disabled")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Expected application/json")
    timestamps = request.headers.getlist("x-aegis-timestamp")
    signatures = request.headers.getlist("x-aegis-signature")
    if (
        len(timestamps) != 1
        or len(signatures) != 1
        or not re.fullmatch(r"[0-9]{10}", timestamps[0])
        or not re.fullmatch(r"sha256=[a-f0-9]{64}", signatures[0])
    ):
        raise HTTPException(401, "Invalid event signature")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16384:
            raise HTTPException(413, "Event exceeds 16 KiB")
        body.extend(chunk)
    expected = hmac.digest(secret, timestamps[0].encode() + b"." + body, "sha256").hex()
    if (
        not hmac.compare_digest("sha256=" + expected, signatures[0])
        or abs(int(time.time()) - int(timestamps[0])) > 300
    ):
        raise HTTPException(401, "Invalid event signature")
    try:
        return Transfer.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid transfer") from exc


class Consumer:
    def __init__(self, store: Store):
        self.store = store
        self.wake = asyncio.Event()
        self.stopping = False

    async def run(self) -> None:
        while not self.stopping:
            self.wake.clear()
            try:
                if await self.store.operation(Operations.consume):
                    await asyncio.sleep(0)
                    continue
            except Exception as exc:
                # The transaction rolled back. Never log SQL parameters or event bodies.
                LOG.error("webhook_consumer_retry error_type=%s", type(exc).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), timeout=2)

    @asynccontextmanager
    async def active(self, enabled: bool) -> AsyncIterator[None]:
        if not enabled:
            yield
            return
        worker = asyncio.create_task(self.run(), name="aegis-inbox")
        try:
            yield
        finally:
            self.stopping = True
            self.wake.set()
            await worker
