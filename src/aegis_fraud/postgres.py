"""One ordered event stream per database, coordinated across gateway replicas."""

import asyncio
from collections.abc import Callable

from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .database import Postgres
from .engine import Engine
from .features import OutOfOrder
from .operations import Operations
from .schema import (
    CaseReport,
    PolicyUpdate,
    PolicyVersion,
    Score,
    Settlement,
    ShadowAlert,
    Transfer,
)
from .security import Tokens, secret
from .store import TABLES, Conflict, Journal, UnknownTransfer


class PostgresLedger:
    def __init__(self, pool: AsyncEngine, engine: Engine, tokens: Tokens):
        self.pool = pool
        self.engine = engine
        self.tokens = tokens
        self.lock = asyncio.Lock()
        self.journal: Journal[Postgres] | None = None

    @classmethod
    async def open(cls, dsn: str, engine: Engine, tokens: Tokens) -> "PostgresLedger":
        url = make_url(dsn)
        if url.drivername not in {"postgresql", "postgresql+asyncpg"}:
            raise ValueError("AEGIS_DATABASE_URL requires PostgreSQL")
        password = secret("AEGIS_PG_PASSWORD")
        if password:
            if url.password is not None:
                raise ValueError("Specify only one database password source")
            url = url.set(password=password)
        instance = cls(
            create_async_engine(
                url.set(drivername="postgresql+asyncpg"), hide_parameters=True, pool_pre_ping=True
            ),
            engine,
            tokens,
        )
        try:
            await instance._run(lambda journal: None)
        except BaseException:
            await instance.close()
            raise
        return instance

    async def _run[T](self, action: Callable[[Journal[Postgres]], T]) -> T:
        def apply(connection: Connection) -> T:
            db = Postgres(connection)
            if self.journal is None:
                schema = TABLES.replace("CREATE VIEW IF NOT EXISTS", "CREATE OR REPLACE VIEW")
                for statement in schema.split(";"):
                    if statement.strip():
                        db.execute(statement)
                self.journal = Journal(db, self.engine, self.tokens)
                self.journal.initialize()
            else:
                self.journal.db = db
            return action(self.journal)

        async with self.lock:
            try:
                async with self.pool.begin() as conn:
                    # READ COMMITTED sees the previous writer's commit after this lock.
                    await conn.exec_driver_sql("SELECT pg_advisory_xact_lock(47850165)")
                    return await conn.run_sync(apply)
            except (Conflict, OutOfOrder, UnknownTransfer):
                # Rejections occur before any ledger mutation.
                raise
            except BaseException:
                # Includes cancellation during commit. Rebuild before the next decision.
                self.journal = None
                raise

    async def score(self, tx: Transfer) -> Score:
        return await self._run(lambda j: j.score(tx))

    async def settle(self, event: Settlement) -> Settlement:
        return await self._run(lambda j: j.settle(event))

    async def policy(self, change: PolicyUpdate | None = None) -> PolicyVersion:
        return await self._run(lambda j: j.policy(change))

    async def case(self, txid: str) -> CaseReport | None:
        return await self._run(lambda j: j.case(txid))

    async def close(self) -> None:
        await self.pool.dispose()

    async def alerts(self, after: int, limit: int) -> list[ShadowAlert]:
        return await self._run(lambda j: j.alerts(after, limit))

    async def snapshot[T](self, fn: Callable[[Operations], T]) -> T:
        async with self.pool.begin() as conn:
            await conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return await conn.run_sync(
                lambda db: fn(Operations(Postgres(db), self.engine, self.tokens))
            )

    async def operation[T](self, fn: Callable[[Operations], T]) -> T:
        return await self._run(lambda journal: journal.operation(fn))
