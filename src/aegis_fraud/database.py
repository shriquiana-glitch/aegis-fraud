"""SQL statements shared by SQLite and the SQLAlchemy asyncpg bridge."""

import sqlite3
from collections.abc import Sequence
from typing import Any

from sqlalchemy.engine import Connection, CursorResult


class Postgres:
    """Only used in AsyncConnection.run_sync, with an active writer transaction."""

    def __init__(self, connection: Connection):
        self.connection = connection

    @staticmethod
    def _bind(sql: str) -> str:
        # All SQL is static or composed of placeholder groups, never user input.
        first, *parts = sql.split("?")
        return first + "".join(f"${i}{part}" for i, part in enumerate(parts, 1))

    def execute(self, sql: str, args: Sequence[object] = ()) -> CursorResult[Any]:
        return self.connection.exec_driver_sql(self._bind(sql), tuple(args))

    def executemany(self, sql: str, rows: list[tuple[str, int]]) -> None:
        self.connection.exec_driver_sql(self._bind(sql), rows)


type ConnectionType = sqlite3.Connection | Postgres
