"""Per-user row scoping.

Every user-owned table is read and written through a `UserScopedRepository`, which is
constructed with a `user_id` and applies `WHERE user_id = :user_id` to every query it
builds. Route handlers and jobs never issue raw queries against user-owned tables, so
forgetting the filter is not possible by accident. The only unscoped access is the
explicitly named `*_unscoped` helpers used by system code (the worker loading a job by id
before it knows the owner, the stale-job sweeper).
"""

import uuid
from typing import Any, Protocol

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute


class UserOwned(Protocol):
    id: Any
    user_id: Any


class UserScopedRepository[M: UserOwned]:
    model: type[M]

    def __init__(self, session: AsyncSession, user_id: uuid.UUID) -> None:
        self.session = session
        self.user_id = user_id

    def _owner_col(self) -> InstrumentedAttribute[uuid.UUID]:
        col: InstrumentedAttribute[uuid.UUID] = self.model.user_id
        return col

    def select(self, *entities: Any) -> Select[Any]:
        """`SELECT <entities or model> ... WHERE user_id = :me`. Use for every read."""
        stmt = select(*entities) if entities else select(self.model)
        return stmt.where(self._owner_col() == self.user_id)

    async def get(self, obj_id: uuid.UUID) -> M | None:
        result = await self.session.execute(self.select().where(self.model.id == obj_id))
        row: M | None = result.scalar_one_or_none()
        return row

    def add(self, obj: M) -> M:
        if obj.user_id is None:
            obj.user_id = self.user_id
        elif obj.user_id != self.user_id:
            raise PermissionError("refusing to write a row owned by another user")
        self.session.add(obj)
        return obj
