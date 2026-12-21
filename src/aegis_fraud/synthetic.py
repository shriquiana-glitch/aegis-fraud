"""Fictional transfer attempts. Scenario names never enter model features."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from random import Random
from typing import Literal

from .features import LOCAL
from .schema import Channel, Transfer

type Scenario = Literal["legitimate", "account_takeover", "smishing", "mule"]
START = datetime(2025, 1, 1, tzinfo=LOCAL)


@dataclass(frozen=True)
class Event:
    transfer: Transfer
    scenario: Scenario

    @property
    def fraud(self) -> bool:
        return self.scenario != "legitimate"


def generate(seed: int = 42, days: int = 40, daily: int = 1500) -> Iterator[Event]:
    """Generate daily activity and linked episodes, ordered by time of attempt."""
    if days < 1 or daily < 100:
        raise ValueError("Use at least one day and 100 background attempts per day")
    rng = Random(seed)
    customers = range(max(100, daily * 2 // 3))
    typical = [rng.lognormvariate(4.6, 0.75) for _ in customers]
    devices = [f"phone-{i}" for i in customers]
    sequence = 0
    # Independent draws preserve the phase 1 stream and its chronological split.
    context = Random(seed + 9137)
    opened: dict[str, datetime] = {}
    baselines = {f"user-{i}": typical[i] for i in customers}

    def payment(i: int, multiplier: float = 1.0) -> int:
        return max(100, round(100 * typical[i] * rng.lognormvariate(0, 0.85) * multiplier))

    def add(
        second: int,
        sender: str,
        recipient: str,
        device: str,
        amount: int,
        channel: Channel,
        scenario: Scenario = "legitimate",
    ) -> None:
        nonlocal sequence
        sequence += 1
        events.append(
            Event(
                Transfer(
                    transaction_id=f"tx-{sequence}",
                    sender=sender,
                    recipient=recipient,
                    device=device,
                    timestamp=midnight + timedelta(seconds=second),
                    amount_minor=amount,
                    channel=channel,
                ),
                scenario,
            )
        )

    for day in range(days):
        midnight = START + timedelta(days=day)
        events: list[Event] = []

        for _ in range(daily):
            i = rng.choice(customers)
            if rng.random() < 0.015:
                devices[i] = f"replacement-{sequence}"
            qr = rng.random() < 0.46
            second = (
                rng.randrange(86400) if rng.random() < 0.12 else rng.randrange(7 * 3600, 22 * 3600)
            )
            if qr and rng.random() < 0.8:
                recipient = f"merchant-{int(rng.random() ** 2 * 90)}"
            elif rng.random() < 0.75:
                recipient = f"user-{(i + rng.randint(1, 5)) % len(customers)}"
            else:
                recipient = f"external-{rng.randrange(400)}"
            scale = 0.45 if qr else 1.0
            if rng.random() < 0.03:
                scale *= 6
            add(
                second,
                f"user-{i}",
                recipient,
                devices[i],
                payment(i, scale),
                "qr" if qr else "bank",
            )

        for episode in range(max(1, daily // 750)):
            tag = f"{day}-{episode}"
            i = rng.choice(customers)
            start = (
                rng.randrange(5 * 3600)
                if rng.random() < 0.62
                else rng.randrange(6 * 3600, 22 * 3600)
            )
            device = f"unknown-{tag}" if rng.random() < 0.85 else devices[i]
            for j in range(rng.randint(2, 5)):
                add(
                    start + j * 24,
                    f"user-{i}",
                    f"external-{rng.randrange(400)}",
                    device,
                    payment(i, rng.uniform(2, 10)),
                    "bank",
                    "account_takeover",
                )

            # A scam ring and a legitimate collection both have many-to-one payments.
            for scam in (True, False):
                collector = f"collector-{tag}-{int(scam)}"
                start = rng.randrange(6 * 3600, 22 * 3600)
                total = 0
                for j, victim in enumerate(rng.sample(customers, rng.randint(3, 7))):
                    amount = payment(victim, rng.uniform(1.5, 7) if scam else 0.6)
                    total += amount
                    add(
                        start + j * 30,
                        f"user-{victim}",
                        collector,
                        devices[victim],
                        amount,
                        "qr" if rng.random() < 0.78 else "bank",
                        "smishing" if scam else "legitimate",
                    )
                if scam or rng.random() < 0.12:
                    for j, share in enumerate((0.56, 0.38)):
                        add(
                            start + 220 + j * 40,
                            collector,
                            f"external-{rng.randrange(400)}",
                            f"device-{collector}",
                            int(total * share),
                            "bank",
                            "mule" if scam else "legitimate",
                        )

        for event in sorted(events, key=lambda event: event.transfer.timestamp):
            tx = event.transfer
            if tx.recipient not in opened:
                # New collectors are more common in scams, but both cohorts overlap.
                recent = 0.8 if event.scenario == "smishing" else 0.17
                age = (
                    context.randrange(7) if context.random() < recent else context.randrange(7, 730)
                )
                opened[tx.recipient] = tx.timestamp - timedelta(days=age, minutes=10)
            # Snapshot of external funds, drawn from the sender's spending scale.
            typical_minor = baselines.get(tx.sender, 250.0) * 100
            available = round(typical_minor * context.lognormvariate(2, 0.9))
            balance = max(available, round(tx.amount_minor * context.uniform(1, 1.25)))
            enriched = tx.model_copy(
                update={
                    "recipient_created_at": opened[tx.recipient],
                    "available_balance_minor": balance,
                }
            )
            yield Event(enriched, event.scenario)
