"""The attempt stream and settled funds have separate state."""

from collections import defaultdict, deque
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import NamedTuple

from .graph import WINDOW, SettlementGraph
from .schema import Factor, Transfer

LOCAL = timezone(timedelta(hours=-4))
BURST = timedelta(minutes=2)


class OutOfOrder(ValueError):
    pass


class Features(NamedTuple):
    amount_bob: float
    amount_ratio: float
    qr: int
    night: int
    unfamiliar_device: int
    first_payment: int
    history_size: int
    outgoing_2m: int
    payee_sources_10m: int
    sender_sources_10m: int
    young_payee: int
    unusual_hour: int
    drain_10m: float
    fan_out: int
    chain: int
    payee_attempts: int

    def describe(self) -> list[str]:
        return [
            f"Transfer amount is BOB {self.amount_bob:,.2f}",
            f"Amount is {self.amount_ratio:.2f} times the sender's recent median"
            if self.history_size
            else "No previous amount baseline",
            "QR transfer" if self.qr else "Bank transfer",
            "Between midnight and 05:00 local time" if self.night else "Outside overnight hours",
            "Unseen device"
            if self.unfamiliar_device
            else ("Familiar device" if self.history_size else "No device history"),
            "No prior settled transfer to payee" if self.first_payment else "Repeat payee",
            f"{self.history_size} recent settled transfers available for comparison",
            f"Sender made {self.outgoing_2m} prior attempts in two minutes (capped at 30)",
            f"Payee received funds from {self.payee_sources_10m} senders in ten minutes",
            f"Sender received funds from {self.sender_sources_10m} accounts in ten minutes",
            "Payee age unknown"
            if self.young_payee < 0
            else (
                "Payee account under seven days old"
                if self.young_payee
                else "Payee at least a week old"
            ),
            "No recent payments within two hours of this local hour"
            if self.unusual_hour
            else "No established hour anomaly",
            f"Ten-minute outflow including this request is {self.drain_10m:.0%} of available funds"
            if self.drain_10m >= 0
            else "Pre-transfer balance unavailable",
            f"{self.fan_out} distinct destinations after recent credits including this request",
            "Third hop of a rapid forwarding chain" if self.chain else "No rapid three-hop chain",
            f"{self.payee_attempts} distinct accounts attempted to pay this payee in ten minutes",
        ]

    def rules(self) -> list[Factor]:
        matches: list[Factor] = []
        if self.outgoing_2m >= 3:
            matches.append(
                Factor(
                    code="velocity",
                    explanation=(
                        f"At least {self.outgoing_2m + 1} attempts in two minutes, current included"
                    ),
                )
            )
        if self.history_size >= 5 and self.unfamiliar_device and self.amount_ratio >= 6:
            matches.append(
                Factor(
                    code="device_amount",
                    explanation=(
                        f"Unseen device and amount {self.amount_ratio:.1f} times the recent median"
                    ),
                )
            )
        if self.sender_sources_10m >= 3:
            matches.append(
                Factor(
                    code="rapid_forwarding",
                    explanation=(
                        f"Outgoing request after settled credits from {self.sender_sources_10m} "
                        "distinct senders within ten minutes"
                    ),
                )
            )
        if self.chain:
            matches.append(
                Factor(
                    code="multi_hop",
                    explanation=(
                        "Third hop in ten minutes through four accounts with comparable amounts"
                    ),
                )
            )
        if self.fan_out >= 3:
            matches.append(
                Factor(
                    code="fan_out",
                    explanation=(
                        f"Proposed split to {self.fan_out} destinations after recent credits"
                    ),
                )
            )
        return matches


class History:
    def __init__(self) -> None:
        self.profiles: dict[str, deque[Transfer]] = defaultdict(lambda: deque(maxlen=30))
        self.attempts: dict[str, deque[datetime]] = defaultdict(lambda: deque(maxlen=30))
        self.targets: dict[str, deque[tuple[datetime, str]]] = defaultdict(
            lambda: deque(maxlen=100)
        )
        self.paid: set[tuple[str, str]] = set()
        self.graph = SettlementGraph()
        self.last: datetime | None = None

    def fork(self) -> "History":
        """Clone mutable buffers while sharing immutable transfer objects."""
        snapshot = History()
        snapshot.last = self.last
        snapshot.graph = deepcopy(self.graph)
        snapshot.paid = self.paid.copy()
        snapshot.profiles.update({k: v.copy() for k, v in self.profiles.items()})
        snapshot.attempts.update({k: v.copy() for k, v in self.attempts.items()})
        snapshot.targets.update({k: v.copy() for k, v in self.targets.items()})
        return snapshot

    def check_time(self, at: datetime) -> None:
        if self.last is not None and at < self.last:
            raise OutOfOrder("Event predates the latest recorded event")

    def read(self, tx: Transfer) -> Features:
        self.check_time(tx.timestamp)
        signals = self.graph.inspect(tx)
        prior = self.profiles[tx.sender]
        hour = tx.timestamp.astimezone(LOCAL).hour
        unusual = len(prior) >= 10 and all(
            2 < (hour - o.timestamp.astimezone(LOCAL).hour) % 24 < 22 for o in prior
        )
        age = tx.recipient_created_at
        balance = tx.available_balance_minor
        drain = (
            (signals.sent + tx.amount_minor) / (signals.sent + balance)
            if balance is not None
            else -1.0
        )
        return Features(
            tx.amount_minor / 100,
            tx.amount_minor / median(o.amount_minor for o in prior) if prior else 1.0,
            int(tx.channel == "qr"),
            int(hour < 5),
            int(bool(prior) and all(o.device != tx.device for o in prior)),
            int((tx.sender, tx.recipient) not in self.paid),
            len(prior),
            sum(t > tx.timestamp - BURST for t in self.attempts[tx.sender]),
            signals.payee_sources,
            signals.sender_sources,
            int(tx.timestamp - age < timedelta(days=7)) if age else -1,
            int(unusual),
            drain,
            signals.fan_out,
            signals.chain,
            len({s for t, s in self.targets[tx.recipient] if t > tx.timestamp - WINDOW}),
        )

    def attempt(self, tx: Transfer) -> None:
        self.check_time(tx.timestamp)
        self.last = tx.timestamp
        self.attempts[tx.sender].append(tx.timestamp)
        self.targets[tx.recipient].append((tx.timestamp, tx.sender))

    def settle(self, tx: Transfer, at: datetime) -> None:
        self.check_time(at)
        self.last = at
        self.profiles[tx.sender].append(tx)
        self.paid.add((tx.sender, tx.recipient))
        self.graph.add(tx, at)
