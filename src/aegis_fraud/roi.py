"""Bounded historical replay with no writes or access to live transaction history."""

import csv
import io
import json
from collections import Counter
from collections.abc import Iterator
from decimal import ROUND_HALF_UP, Decimal
from secrets import token_bytes
from threading import BoundedSemaphore
from time import perf_counter_ns
from typing import Annotated, Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .bolivia import assess
from .engine import Artifact, Engine
from .features import History, OutOfOrder
from .schema import PolicyVersion, Transfer
from .security import Tokens

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 5000
type Cost = Annotated[Decimal, Field(ge=0, le=10**9, decimal_places=2)]
type Rate = Annotated[Decimal, Field(ge=0, le=1, decimal_places=4)]


class Assumptions(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    challenge_effectiveness: Rate = Decimal("0.50")
    block_effectiveness: Rate = Decimal("1.00")
    challenge_cost_bob: Cost = Decimal("0.50")
    false_block_cost_bob: Cost = Decimal("10.00")
    fixed_cost_bob: Cost = Decimal("100.00")


class Historical(Transfer):
    is_fraud: bool = Field(strict=True)
    settled: bool = Field(strict=True)


class Impact(BaseModel):
    mode: Literal["shadow"] = "shadow"
    model_version: str
    policy_version: int
    transactions: int
    legitimate_transactions: int
    legitimate_customers: int
    fraud_transactions: int
    recommendations: dict[str, int]
    signals: dict[str, int]
    calendar: dict[str, int]
    legitimate_challenges: int
    false_blocks: int
    challenged_customer_pct: float | None
    falsely_blocked_customer_pct: float | None
    legitimate_challenge_pct: float | None
    false_block_pct: float | None
    flagged_fraud_bob: Decimal
    blocked_bob: Decimal
    challenged_bob: Decimal
    protected_bob: Decimal
    estimated_avoided_bob: Decimal
    estimated_cost_bob: Decimal
    net_savings_bob: Decimal
    roi_pct: Decimal | None
    mean_response_ms: float
    assumptions: Assumptions


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def pct(count: int, total: int) -> float | None:
    return round(100 * count / total, 4) if total else None


async def read_batch(request: Request) -> tuple[str, bytes]:
    mime = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if mime not in {"text/csv", "application/json"}:
        raise HTTPException(415, "Expected text/csv or application/json")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "Maximum batch size is 2 MiB")
        data.extend(chunk)
    return mime, bytes(data)


def parse_csv(text: str) -> Iterator[Historical]:
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    names = next(reader, [])
    required = {name for name, field in Historical.model_fields.items() if field.is_required()}
    if (
        len(names) != len(set(names))
        or not required.issubset(names)
        or set(names) - set(Historical.model_fields)
    ):
        raise HTTPException(422, "Invalid CSV header. Use the labeled template.")
    for index, row in enumerate(reader, 2):
        if index > MAX_ROWS + 1:
            raise HTTPException(413, "Maximum 5000 rows")
        try:
            values: dict[str, object] = {}
            for field, value in zip(names, row, strict=True):
                value = value.strip()
                if not value and field not in required:
                    continue
                if field in (
                    "is_fraud",
                    "settled",
                    "is_new_ip_country",
                    "accessibility_overlay_active",
                    "qr_payload_mismatch",
                ):
                    if value.lower() not in {"1", "0", "true", "false"}:
                        raise ValueError
                    values[field] = value.lower() in {"true", "1"}
                elif field.endswith("_minor"):
                    if not value.isascii() or not value.isdigit():
                        raise ValueError
                    values[field] = int(value)
                else:
                    values[field] = value
            yield Historical.model_validate(values)
        except ValueError as exc:
            raise HTTPException(422, f"Invalid CSV record {index}") from exc


def parse(mime: str, payload: bytes) -> list[Historical]:
    try:
        text = payload.decode("utf-8-sig")
        if mime == "text/csv":
            rows = list(parse_csv(text))
        else:
            data = json.loads(text)
            if not isinstance(data, list):
                raise ValueError
            if len(data) > MAX_ROWS:
                raise HTTPException(413, "Maximum 5000 rows")
            rows = [Historical.model_validate(row) for row in data]
    except (csv.Error, ValueError, RecursionError) as exc:
        raise HTTPException(422, "Invalid UTF-8 or labeled batch") from exc
    if not rows or len({row.transaction_id for row in rows}) != len(rows):
        raise HTTPException(422, "A nonempty batch with unique transaction IDs is required")
    return rows


def replay(engine: Engine, rows: list[Historical], costs: Assumptions) -> Impact:
    history = History()
    tokens = Tokens(token_bytes(32))
    clients: dict[str, set[str]] = {"allow": set(), "challenge": set(), "block": set()}
    genuine: Counter[str] = Counter()
    actions: Counter[str] = Counter(allow=0, challenge=0, block=0)
    settled: Counter[str] = Counter()
    signals: Counter[str] = Counter()
    calendar: Counter[str] = Counter()
    elapsed = flagged = 0
    for index, row in enumerate(rows, 1):
        # The two historical labels are never visible to the decision function.
        tx = Transfer.model_validate(row.model_dump(exclude={"is_fraud", "settled"}))
        start = perf_counter_ns()
        tx = tokens.transfer(tx)
        try:
            features = history.read(tx)
        except OutOfOrder as exc:
            raise HTTPException(422, f"Out-of-order transaction at position {index}") from exc
        rules = history.policy_rules(tx, features, engine.policy)
        context = assess(tx, features, engine.policy, history)
        result = engine.batch([(tx, features)], [rules], [context])[0]
        history.attempt(tx)
        elapsed += perf_counter_ns() - start
        action = result.recommendation
        actions[action] += 1
        calendar.update(context.calendar)
        signals.update(
            {s.code for s in result.triggered_rules + context.signals + result.challenge_reasons}
        )
        if row.is_fraud:
            if action != "allow":
                flagged += tx.amount_minor
                if row.settled:
                    settled[action] += tx.amount_minor
        else:
            clients[action].add(tx.sender)
            genuine[action] += 1
        # Only actual historical postings enter the replay graph.
        if row.settled:
            history.settle(tx, tx.timestamp)
    blocked = Decimal(settled["block"]) / 100
    challenged = Decimal(settled["challenge"]) / 100
    benefit = cents(
        blocked * costs.block_effectiveness + challenged * costs.challenge_effectiveness
    )
    expense = cents(
        costs.fixed_cost_bob
        + actions["challenge"] * costs.challenge_cost_bob
        + genuine["block"] * costs.false_block_cost_bob
    )
    net = benefit - expense
    n = genuine.total()
    customers = len(set.union(*clients.values()))
    return Impact(
        model_version=engine.version,
        policy_version=engine.policy.version,
        transactions=len(rows),
        legitimate_transactions=n,
        legitimate_customers=customers,
        fraud_transactions=len(rows) - n,
        recommendations=dict(actions),
        signals=dict(signals),
        calendar=dict(calendar),
        legitimate_challenges=genuine["challenge"],
        false_blocks=genuine["block"],
        challenged_customer_pct=pct(len(clients["challenge"]), customers),
        falsely_blocked_customer_pct=pct(len(clients["block"]), customers),
        legitimate_challenge_pct=pct(genuine["challenge"], n),
        false_block_pct=pct(genuine["block"], n),
        flagged_fraud_bob=cents(Decimal(flagged) / 100),
        blocked_bob=cents(blocked),
        challenged_bob=cents(challenged),
        protected_bob=cents(blocked + challenged),
        estimated_avoided_bob=benefit,
        estimated_cost_bob=expense,
        net_savings_bob=net,
        roi_pct=cents(net * 100 / expense) if expense else None,
        mean_response_ms=round(elapsed / len(rows) / 1e6, 4),
        assumptions=costs,
    )


class Simulator:
    def __init__(self, artifact: Artifact):
        self.artifact = artifact
        self.slot = BoundedSemaphore(1)

    def run(self, mime: str, payload: bytes, policy: PolicyVersion, costs: Assumptions) -> Impact:
        if not self.slot.acquire(blocking=False):
            raise HTTPException(429, "A replay is already running")
        try:
            rows = parse(mime, payload)
            engine = Engine(self.artifact, mode="shadow")
            engine.policy = policy
            return replay(engine, rows, costs)
        finally:
            self.slot.release()
