from unittest.mock import create_autospec
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap.journal import ServiceJournal

CHAT = UUID(int=1)
OTHER = UUID(int=2)
ACCOUNT = UUID(int=3)


async def test_append_uses_callers_transaction_to_queue_the_change() -> None:
    session = create_autospec(AsyncSession, instance=True)
    journal = ServiceJournal(session, "chat")
    session.in_transaction.return_value = False
    with pytest.raises(RuntimeError):
        await journal.append(CHAT, 7, "message.created", OTHER)
    session.execute.assert_not_awaited()
    session.in_transaction.return_value = True
    await journal.append(CHAT, 7, "message.created", OTHER)
    session.execute.assert_awaited_once()
    statement, params = session.execute.await_args.args
    assert statement.table.name == "service_outbox"
    assert statement.compile().params["kind"] == "chat.changed"
    assert params == {
        "event_topic": "chat.events.v1",
        "chat": CHAT,
        "position": 7,
        "event_kind": "message.created",
        "entity": OTHER,
        "action": None,
        "subject": None,
        "hint": {"seq": 7, "kind": "message.created", "entity_id": str(OTHER)},
    }
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


async def test_user_change_requires_transaction_and_never_appends_a_chat_event() -> None:
    session = create_autospec(AsyncSession, instance=True)
    journal = ServiceJournal(session, "chat")
    session.in_transaction.return_value = False
    with pytest.raises(RuntimeError):
        await journal.user_changed(ACCOUNT)
    session.execute.assert_not_awaited()

    session.in_transaction.return_value = True
    await journal.user_changed(ACCOUNT)
    session.execute.assert_awaited_once()
    statement, params = session.execute.await_args.args
    assert statement.table.name == "service_outbox"
    assert params == [
        {"topic": "chat.events.v1", "key": ACCOUNT, "kind": "user.changed", "payload": {}}
    ]
    session.add.assert_not_called()
    session.commit.assert_not_called()
    session.rollback.assert_not_called()
