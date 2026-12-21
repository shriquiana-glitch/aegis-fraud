"""Point-in-time features shared by offline replay and live decisions."""

from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import NamedTuple

import networkx as nx

from .schema import Factor, Transfer

LOCAL = timezone(timedelta(hours=-4))
WINDOW = timedelta(minutes=10)
BURST = timedelta(minutes=2)


class OutOfOrder(ValueError):
    pass


class Features(NamedTuple):
    amount_bob: float
    amount_ratio: float
    qr: int
    night: int
    unfamiliar_device: int
    unfamiliar_payee: int
    history_size: int
    outgoing_2m: int
    payee_sources_10m: int
    sender_sources_10m: int

    def describe(self) -> list[str]:
        def familiarity(flag: int) -> str:
            if not self.history_size:
                return "no prior history"
            return "unseen" if flag else "previously seen"

        return [
            f"Transfer amount is BOB {self.amount_bob:,.2f}",
            f"Amount is {self.amount_ratio:.2f} times the sender's recent median"
            if self.history_size
            else "No previous amount baseline",
            "QR transfer" if self.qr else "Bank transfer",
            "Between midnight and 05:00 local time" if self.night else "Outside overnight hours",
            f"Device familiarity in recent attempts — {familiarity(self.unfamiliar_device)}",
            f"Payee familiarity in recent attempts — {familiarity(self.unfamiliar_payee)}",
            f"{self.history_size} recent attempts available for comparison",
            f"Sender made at least {self.outgoing_2m} other attempts in two minutes",
            f"Payee targeted by {self.payee_sources_10m} distinct senders in ten minutes",
            f"Sender targeted by {self.sender_sources_10m} distinct accounts in ten minutes",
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
                        f"Outgoing attempt after {self.sender_sources_10m} distinct accounts "
                        "targeted this sender within ten minutes"
                    ),
                )
            )
        return matches


class History:
    """Single writer. Only earlier attempts contribute to a decision."""

    def __init__(self, max_accounts: int = 50_000) -> None:
        self.profiles: OrderedDict[str, deque[Transfer]] = OrderedDict()
        self.max_accounts = max_accounts
        self.graph: nx.DiGraph[str] = nx.DiGraph()
        self.edges: deque[tuple[datetime, str, str]] = deque()
        self.last: datetime | None = None

    def _expire(self, now: datetime) -> None:
        while self.edges and self.edges[0][0] <= now - WINDOW:
            _, source, target = self.edges.popleft()
            self.graph[source][target]["count"] -= 1
            if not self.graph[source][target]["count"]:
                self.graph.remove_edge(source, target)
                for node in (source, target):
                    if self.graph.degree(node) == 0:
                        self.graph.remove_node(node)

    def _sources(self, account: str) -> int:
        return len(self.graph.pred[account]) if account in self.graph else 0

    def read(self, tx: Transfer) -> Features:
        if self.last is not None and tx.timestamp < self.last:
            raise OutOfOrder("Transfer predates the latest recorded attempt")
        self._expire(tx.timestamp)
        prior = self.profiles.get(tx.sender, deque())
        return Features(
            amount_bob=tx.amount_minor / 100,
            amount_ratio=tx.amount_minor / median(o.amount_minor for o in prior) if prior else 1.0,
            qr=int(tx.channel == "qr"),
            night=int(tx.timestamp.astimezone(LOCAL).hour < 5),
            unfamiliar_device=int(bool(prior) and all(o.device != tx.device for o in prior)),
            unfamiliar_payee=int(bool(prior) and all(o.recipient != tx.recipient for o in prior)),
            history_size=len(prior),
            outgoing_2m=sum(o.timestamp > tx.timestamp - BURST for o in prior),
            payee_sources_10m=self._sources(tx.recipient),
            sender_sources_10m=self._sources(tx.sender),
        )

    def record(self, tx: Transfer) -> None:
        self.last = tx.timestamp
        profile = self.profiles.setdefault(tx.sender, deque(maxlen=30))
        profile.append(tx)
        self.profiles.move_to_end(tx.sender)
        if len(self.profiles) > self.max_accounts:
            self.profiles.popitem(last=False)
        if self.graph.has_edge(tx.sender, tx.recipient):
            self.graph[tx.sender][tx.recipient]["count"] += 1
        else:
            self.graph.add_edge(tx.sender, tx.recipient, count=1)
        self.edges.append((tx.timestamp, tx.sender, tx.recipient))
