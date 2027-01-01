"""SQL work behind Chat's private v1 snapshot for Inbox."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock, create_autospec
from uuid import UUID, uuid4

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.conversations.application.ports.outbound import (
    ConversationRepository,
    ProfileReader,
)
from simplechat.conversations.application.use_cases import ConversationService
from simplechat.conversations.domain import DirectEntry
from simplechat.conversations.infrastructure.integrations import PreviewAdapter
from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore

ACTOR = uuid4()
NOW = datetime.now(UTC)


async def test_unread_scans_per_200_chats_on_cold_warm_and_single_change():
    # Let the real preview adapter compile SQL, without requiring PostgreSQL.
    entries = [
        DirectEntry(uuid4(), uuid4(), None, NOW, 20, 2, title=f"Группа {i}") for i in range(200)
    ]
    db = create_autospec(AsyncSession, instance=True)
    db.execute.return_value = []
    repository = create_autospec(ConversationRepository, instance=True)
    repository.entries.return_value = entries
    profiles = create_autospec(ProfileReader, instance=True)
    profiles.profiles.return_value = {}
    service = ConversationService(
        Mock(transaction=Mock(return_value=nullcontext())),
        repository,
        profiles,
        PreviewAdapter(SqlMessageStore(db)),
        Mock(),
        Mock(),
        Mock(),
    )

    def measured():
        recounted, previewed = set(), set()
        for call in db.execute.await_args_list:
            compiled = call.args[0].compile(dialect=postgresql.dialect())
            ids = {v for v in compiled.params.values() if isinstance(v, UUID)} - {ACTOR}
            assert "JOIN LATERAL" in str(compiled)
            previewed.update(ids)
            if "count(*)" in str(compiled):
                recounted.update(ids)
        db.execute.reset_mock()
        assert previewed == {e.chat_id for e in entries}
        return recounted

    cold = await service.snapshot(ACTOR, {})
    assert cold.total == 200 and not cold.reuse and len(measured()) == 200
    known = {e.membership_id: (e.chat_id, 20, 2) for e in entries}
    warm = await service.snapshot(ACTOR, known)
    assert len(warm.reuse) == 200 and not measured()
    entries[0] = replace(entries[0], last_read_seq=4)
    changed = await service.snapshot(ACTOR, known)
    assert len(changed.reuse) == 199 and measured() == {entries[0].chat_id}
