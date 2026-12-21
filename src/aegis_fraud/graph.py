"""Temporal graph of confirmed settlements. A candidate never creates an edge."""

from collections import deque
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


class SettlementGraph:
    def __init__(self) -> None:
        self.network: nx.MultiDiGraph[str] = nx.MultiDiGraph()
        self.recent: deque[Flow] = deque()
        self.sequence = 0

    def add(self, tx: Transfer, at: datetime) -> None:
        self.expire(at)
        self.sequence += 1
        edge = Flow(tx.sender, tx.recipient, at, self.sequence, tx.amount_minor)
        self.network.add_edge(edge.source, edge.target, key=edge.order, flow=edge)
        self.recent.append(edge)

    def expire(self, now: datetime) -> None:
        while self.recent and self.recent[0].at <= now - WINDOW:
            edge = self.recent.popleft()
            self.network.remove_edge(edge.source, edge.target, edge.order)
            for node in (edge.source, edge.target):
                if not self.network.pred[node] and not self.network.succ[node]:
                    self.network.remove_node(node)

    def _incoming(self, account: str) -> list[Flow]:
        if account not in self.network:
            return []
        return [
            data["flow"] for group in self.network.pred[account].values() for data in group.values()
        ]

    def _chain(self, tx: Transfer, incoming: list[Flow]) -> bool:
        # Require three directed, ordered hops through four distinct accounts.
        for middle in incoming:
            if middle.source == tx.recipient or not comparable(middle.amount, tx.amount_minor):
                continue
            for first in self._incoming(middle.source):
                if (
                    first.order < middle.order
                    and first.source not in (tx.sender, tx.recipient)
                    and comparable(first.amount, middle.amount)
                ):
                    return True
        return False

    def inspect(self, tx: Transfer) -> Signals:
        self.expire(tx.timestamp)
        g = self.network
        incoming = self._incoming(tx.sender)
        outgoing: list[Flow] = []
        if tx.sender in g:
            outgoing = [
                data["flow"] for group in g.succ[tx.sender].values() for data in group.values()
            ]
        destinations: set[str] = set()
        if incoming:
            earliest = min(edge.order for edge in incoming)
            destinations = {edge.target for edge in outgoing if edge.order > earliest}
            destinations.add(tx.recipient)
        return Signals(
            len(g.pred[tx.recipient]) if tx.recipient in g else 0,
            len({edge.source for edge in incoming}),
            len(destinations),
            int(self._chain(tx, incoming)),
            sum(edge.amount for edge in outgoing),
        )


def comparable(received: int, forwarded: int) -> bool:
    """Allow partial dispersal and a small pre-existing balance."""
    return received <= 5 * forwarded and 4 * forwarded <= 5 * received
