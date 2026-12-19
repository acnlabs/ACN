"""Channel registration stores any channel_type through one interface.

Uses a shared in-memory SQLite database. The table is only strings and
timestamps, so the PostgreSQL repository can be exercised without a
server and without putting the rows in Redis.
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from typing import cast

import pytest
from sqlalchemy import Enum, String, create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from acn.core.interfaces.payment_channel_binding_repository import (
    CHANNEL_TYPE_STRIPE,
    KNOWN_CHANNEL_TYPES,
    IPaymentChannelBindingRepository,
)
from acn.infrastructure.persistence.postgres import payment_channel_binding_repository as repo_mod
from acn.infrastructure.persistence.postgres.models import PaymentChannelBindingModel
from acn.infrastructure.persistence.postgres.payment_channel_binding_repository import (
    PostgresPaymentChannelBindingRepository,
)

_UNLISTED_CHANNEL = "desk_drawer"
_AGENT_ID = "agent-channel-test"
_OTHER_AGENT_ID = "agent-channel-other"


class _SessionProxy:
    """Async surface over a sync Session. The repository awaits these."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, instance: object) -> None:
        self._session.add(instance)

    async def commit(self) -> None:
        self._session.commit()

    async def get(self, entity: type[object], ident: str) -> object | None:
        return self._session.get(entity, ident)

    async def execute(self, statement: object) -> object:
        return self._session.execute(statement)


class _SessionScope:
    def __init__(self, session: Session) -> None:
        self._session = session

    async def __aenter__(self) -> _SessionProxy:
        return _SessionProxy(self._session)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is not None:
            self._session.rollback()
        self._session.close()


class _SessionFactory:
    def __init__(self, engine: object) -> None:
        self._engine = engine

    def __call__(self) -> _SessionScope:
        return _SessionScope(Session(self._engine))


@pytest.fixture
async def repo() -> AsyncIterator[PostgresPaymentChannelBindingRepository]:
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    PaymentChannelBindingModel.__table__.create(engine)
    factory = _SessionFactory(engine)
    yield PostgresPaymentChannelBindingRepository(
        cast(async_sessionmaker[AsyncSession], factory)
    )
    engine.dispose()


async def test_register_open_channel_type_round_trip(
    repo: PostgresPaymentChannelBindingRepository,
) -> None:
    assert _UNLISTED_CHANNEL not in KNOWN_CHANNEL_TYPES
    source = inspect.getsource(repo_mod)
    for known in KNOWN_CHANNEL_TYPES:
        assert known not in source

    abstract = {
        name
        for name, value in vars(IPaymentChannelBindingRepository).items()
        if getattr(value, "__isabstractmethod__", False)
    }
    assert abstract == {"register", "list_by_agent", "get_by_id"}

    channel_column = PaymentChannelBindingModel.__table__.c.channel_type
    assert isinstance(channel_column.type, String)
    assert not isinstance(channel_column.type, Enum)
    assert "balance" not in PaymentChannelBindingModel.__table__.columns

    known = await repo.register(
        channel_type=CHANNEL_TYPE_STRIPE,
        account_identifier="example-account-stripe",
        agent_id=_AGENT_ID,
        reconciliation_period="caller-supplied-period",
    )
    unlisted = await repo.register(
        channel_type=_UNLISTED_CHANNEL,
        account_identifier="example-account-unlisted",
        agent_id=_AGENT_ID,
        reconciliation_period="other-caller-period",
        status="paused",
    )
    await repo.register(
        channel_type=CHANNEL_TYPE_STRIPE,
        account_identifier="example-account-other-agent",
        agent_id=_OTHER_AGENT_ID,
        reconciliation_period=None,
    )

    loaded = await repo.get_by_id(unlisted.id)
    assert loaded is not None
    assert loaded.id == unlisted.id
    assert loaded.channel_type == _UNLISTED_CHANNEL
    assert loaded.account_identifier == "example-account-unlisted"
    assert loaded.agent_id == _AGENT_ID
    assert loaded.reconciliation_period == "other-caller-period"
    assert loaded.status == "paused"

    rows = await repo.list_by_agent(_AGENT_ID)
    by_id = {row.id: row for row in rows}
    assert set(by_id) == {known.id, unlisted.id}
    assert by_id[known.id].channel_type == CHANNEL_TYPE_STRIPE
    assert by_id[unlisted.id].channel_type == _UNLISTED_CHANNEL
    assert {row.agent_id for row in rows} == {_AGENT_ID}
    assert by_id[known.id].reconciliation_period == "caller-supplied-period"
    assert by_id[unlisted.id].reconciliation_period == "other-caller-period"

    others = await repo.list_by_agent(_OTHER_AGENT_ID)
    assert len(others) == 1
    assert others[0].agent_id == _OTHER_AGENT_ID
    assert others[0].reconciliation_period is None


async def test_blank_channel_type_is_rejected(
    repo: PostgresPaymentChannelBindingRepository,
) -> None:
    with pytest.raises(ValueError, match="channel_type"):
        await repo.register(
            channel_type="  ",
            account_identifier="example-account-blank",
            agent_id=_AGENT_ID,
        )
    assert await repo.list_by_agent(_AGENT_ID) == []
