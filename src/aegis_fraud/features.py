"""The attempt stream and settled funds have separate state."""

from collections import defaultdict, deque
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import NamedTuple

from .graph import WINDOW, SettlementGraph
from .schema import Factor, Policy, Transfer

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
    split_sources: int
    split_total_bob: float
    forwarding_ratio: float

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
            f"{self.split_sources} senders of similar small payments including this request",
            f"Similar small payments including this request total BOB {self.split_total_bob:,.2f}",
            f"Proposed outflow is {self.forwarding_ratio:.0%} of recent net credits"
            if self.forwarding_ratio >= 0
            else "No positive recent net credits",
        ]

    def challenges(self, probability: float, policy: Policy) -> list[Factor]:
        reasons = []
        if policy.challenge_threshold <= probability < policy.block_threshold:
            reasons.append(
                Factor(code="medium_risk", explanation="Score requires step-up authentication")
            )
        if (
            self.history_size
            and not self.unfamiliar_device
            and self.first_payment
            and self.drain_10m >= policy.drain_threshold
        ):
            reasons.append(
                Factor(
                    code="smishing_drain",
                    explanation=(
                        f"Familiar device, new recipient, {self.drain_10m:.0%} balance drain"
                    ),
                )
            )
        return reasons

    def rules(self, policy: Policy | None = None) -> list[Factor]:
        matches: list[Factor] = []
        if self.outgoing_2m + 1 >= (policy.velocity_limit if policy else 4):
            seconds = policy.velocity_window_seconds if policy else 120
            matches.append(
                Factor(
                    code="velocity",
                    explanation=(
                        f"At least {self.outgoing_2m + 1} attempts in {seconds}s, current included"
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
        if self.split_sources >= (policy.smurfing_min_senders if policy else 5) and (
            self.split_total_bob >= (float(policy.smurfing_total_bob) if policy else 500)
        ):
            matches.append(
                Factor(
                    code="smurfing",
                    explanation=(
                        f"{self.split_sources} senders of similar small payments totaling BOB "
                        f"{self.split_total_bob:,.2f} in ten minutes including this request"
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
        self.medians: dict[str, float] = {}
        self.devices: dict[str, set[str]] = {}
        self.hours: dict[str, set[int]] = {}
        self.graph = SettlementGraph()
        self.last: datetime | None = None
        self.device_attempts: dict[tuple[str, str], deque[tuple[datetime, int]]] = defaultdict(
            lambda: deque(maxlen=2)
        )

    def fork(self) -> "History":
        """Clone mutable buffers while sharing immutable transfer objects."""
        snapshot = History()
        snapshot.last = self.last
        snapshot.device_attempts.update({k: v.copy() for k, v in self.device_attempts.items()})
        snapshot.graph = deepcopy(self.graph)
        snapshot.paid = self.paid.copy()
        snapshot.medians = self.medians.copy()
        snapshot.devices = self.devices.copy()
        snapshot.hours = self.hours.copy()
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
        unusual = len(prior) >= 10 and hour not in self.hours[tx.sender]
        net = sum(f.amount for f in self.graph.credits.get(tx.sender, ())) - signals.sent
        age = tx.recipient_created_at
        balance = tx.available_balance_minor
        drain = (
            (signals.sent + tx.amount_minor) / (signals.sent + balance)
            if balance is not None
            else -1.0
        )
        return Features(
            tx.amount_minor / 100,
            tx.amount_minor / self.medians[tx.sender] if prior else 1.0,
            int(tx.channel == "qr"),
            int(hour < 5),
            int(bool(prior) and tx.device not in self.devices[tx.sender]),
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
            signals.split_sources,
            signals.split_total / 100,
            tx.amount_minor / net if net > 0 else -1.0,
        )

    def policy_rules(self, tx: Transfer, row: Features, policy: Policy) -> list[Factor]:
        # Keep the original two-minute and BOB 250 model inputs stable.
        if policy.velocity_window_seconds != 120:
            cutoff = tx.timestamp - timedelta(seconds=policy.velocity_window_seconds)
            row = row._replace(outgoing_2m=sum(at > cutoff for at in self.attempts[tx.sender]))
        if policy.smurfing_max_bob != 250:
            sources, total = self.graph.split(tx, int(policy.smurfing_max_bob * 100))
            row = row._replace(split_sources=sources, split_total_bob=total / 100)
        return row.rules(policy)

    def attempt(self, tx: Transfer) -> None:
        self.check_time(tx.timestamp)
        self.device_attempts[tx.sender, tx.device].append((tx.timestamp, tx.amount_minor))
        self.last = tx.timestamp
        self.attempts[tx.sender].append(tx.timestamp)
        self.targets[tx.recipient].append((tx.timestamp, tx.sender))

    def settle(self, tx: Transfer, at: datetime) -> None:
        self.check_time(at)
        self.last = at
        recent = self.profiles[tx.sender]
        recent.append(tx)
        self.medians[tx.sender] = median(o.amount_minor for o in recent)
        self.devices[tx.sender] = {o.device for o in recent}
        hours = {o.timestamp.astimezone(LOCAL).hour for o in recent}
        self.hours[tx.sender] = {(h + delta) % 24 for h in hours for delta in range(-2, 3)}
        self.paid.add((tx.sender, tx.recipient))
        self.graph.add(tx, at)
