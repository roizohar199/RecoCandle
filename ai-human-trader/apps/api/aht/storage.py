from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, delete, insert, select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Checkpoint(Base):
    __tablename__ = "checkpoint"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class Audit(Base):
    __tablename__ = "audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str] = mapped_column(String(24), index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class Nonce(Base):
    __tablename__ = "bridge_nonce"
    value: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[int] = mapped_column(Integer, index=True)


Event = tuple[str, str, dict[str, Any]]


class Store:
    def __init__(self, url: str):
        self.engine = create_async_engine(url, pool_pre_ping=True)

    async def initialize(self) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(select(Checkpoint.id).limit(1))

    async def checkpoint(self) -> dict[str, Any]:
        async with self.engine.connect() as connection:
            data = await connection.scalar(select(Checkpoint.data).where(Checkpoint.id == 1))
            return dict(data or {})

    async def commit(self, state: dict[str, Any], events: list[Event]) -> None:
        now = datetime.now(UTC)
        async with self.engine.begin() as connection:
            if events:
                await connection.execute(insert(Audit), [
                    dict(event_id=key, created_at=now, kind=kind, data=data)
                    for key, kind, data in events
                ])
            await connection.execute(delete(Checkpoint).where(Checkpoint.id == 1))
            await connection.execute(insert(Checkpoint).values(id=1, data=state))

    async def claim_nonce(self, value: str, now: int) -> bool:
        from sqlalchemy.exc import IntegrityError

        try:
            async with self.engine.begin() as connection:
                await connection.execute(delete(Nonce).where(Nonce.created_at < now - 90))
                await connection.execute(insert(Nonce).values(value=value, created_at=now))
        except IntegrityError:
            return False
        return True

    async def history(self, kind: str | None = None, limit: int = 200,
                      before: int | None = None) -> list[dict[str, Any]]:
        query = select(Audit.id, Audit.created_at, Audit.kind, Audit.event_id, Audit.data)
        if kind:
            query = query.where(Audit.kind == kind)
        if before is not None:
            query = query.where(Audit.id < before)
        async with self.engine.connect() as connection:
            rows = await connection.execute(query.order_by(Audit.id.desc()).limit(limit))
            return [{"sequence": row.id, "recorded_at": row.created_at.replace(tzinfo=UTC).isoformat(),
                     "kind": row.kind, "id": row.event_id, "data": row.data} for row in rows]

    async def get_event(self, event_id: str) -> dict[str, Any] | None:
        async with self.engine.connect() as connection:
            return await connection.scalar(select(Audit.data).where(Audit.event_id == event_id))

    async def close(self) -> None:
        await self.engine.dispose()
