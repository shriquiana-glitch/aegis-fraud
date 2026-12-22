"""Temporal graph of confirmed settlements. A candidate never creates an edge."""

from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import NamedTuple

import networkx as nx

from .schema import Transfer

WINDOW = timedelta(minutes=10)


class Flow(NamedTuple):
    source: str
    target: str
    at: datetime
    order: int
    amount: int


class Signals(NamedTuple):
    payee_sources: int
    sender_sources: int
    fan_out: int
    chain: int
    sent: int
    split_sources: int
    split_total: int


class SettlementGraph:
    def __init__(self) -> None:
        self.network: nx.MultiDiGraph[str] = nx.MultiDiGraph()
        self.recent: deque[Flow] = deque()
        self.credits: dict[str, deque[Flow]] = defaultdict(deque)
        self.debits: dict[str, deque[Flow]] = defaultdict(deque)
        self.sequence = 0

    def add(self, tx: Transfer, at: datetime) -> None:
        self.expire(at)
        self.sequence += 1
        edge = Flow(tx.sender, tx.recipient, at, self.sequence, tx.amount_minor)
        self.network.add_edge(edge.source, edge.target, key=edge.order, flow=edge)
        self.recent.append(edge)
        self.credits[edge.target].append(edge)
        self.debits[edge.source].append(edge)

    def expire(self, now: datetime) -> None:
        while self.recent and self.recent[0].at <= now - WINDOW:
            edge = self.recent.popleft()
            for index, key in ((self.credits, edge.target), (self.debits, edge.source)):
                index[key].popleft()
                if not index[key]:
                    del index[key]
            self.network.remove_edge(edge.source, edge.target, edge.order)
            for node in (edge.source, edge.target):
                if not self.network.pred[node] and not self.network.succ[node]:
                    self.network.remove_node(node)

    def _chain(self, tx: Transfer, incoming: deque[Flow]) -> bool:
        # Require three directed, ordered hops through four distinct accounts.
        for middle in incoming:
            if middle.source == tx.recipient or not comparable(middle.amount, tx.amount_minor):
                continue
            for first in self.credits.get(middle.source, ()):
                if (
                    first.order < middle.order
                    and first.source not in (tx.sender, tx.recipient)
                    and comparable(first.amount, middle.amount)
                ):
                    return True
        return False

    def split(self, tx: Transfer, maximum: int) -> tuple[int, int]:
        # Count comparable small credits plus the proposed leg, never previous attempts.
        sources: set[str] = set()
        total = 0
        if tx.amount_minor <= maximum:
            sources.add(tx.sender)
            total = tx.amount_minor
            for edge in self.credits.get(tx.recipient, ()):
                if (
                    edge.amount <= maximum
                    and abs(edge.amount - tx.amount_minor) * 5 <= tx.amount_minor
                ):
                    sources.add(edge.source)
                    total += edge.amount
        return len(sources), total

    def inspect(self, tx: Transfer) -> Signals:
        self.expire(tx.timestamp)
        g = self.network
        incoming = self.credits.get(tx.sender, deque())
        outgoing = self.debits.get(tx.sender, ())
        sources, total = self.split(tx, 25_000)
        destinations: set[str] = set()
        if incoming:
            earliest = incoming[0].order
            destinations = {edge.target for edge in outgoing if edge.order > earliest}
            destinations.add(tx.recipient)
        return Signals(
            len(g.pred[tx.recipient]) if tx.recipient in g else 0,
            len({edge.source for edge in incoming}),
            len(destinations),
            int(self._chain(tx, incoming)),
            sum(edge.amount for edge in outgoing),
            sources,
            total,
        )


def comparable(received: int, forwarded: int) -> bool:
    """Allow partial dispersal and a small pre-existing balance."""
    return received <= 5 * forwarded and 4 * forwarded <= 5 * received
