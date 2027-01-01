"""Public and internal wire limits and delayed work, independent of PostgreSQL."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import Request
from pydantic import ValidationError

from simplechat.bootstrap import transcription, transport, voice_jobs
from simplechat.messaging.infrastructure.persistence.models import VoiceTranscriptionRow


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"error": "details from upstream"},
        {"text": "OK", "error": "deferred"},
        {"text": "я" * 32769},
        {"text": "untrusted\x00"},
        {"text": "OK", "prompt": "not allowed"},
        {"text": "OK", "asset_id": str(uuid4())},
    ],
)
def test_invalid_worker_result_is_rejected(result):
    with pytest.raises(ValidationError):
        transcription.Completion.model_validate({"job_id": uuid4(), "lease": uuid4(), **result})


def test_valid_results_are_bounded_by_utf8_bytes_and_empty_speech_is_supported():
    for result in ({"text": "я" * 32768}, {"text": ""}, {"error": "temporary"}):
        transcription.Completion.model_validate({"job_id": uuid4(), "lease": uuid4(), **result})


def test_transcription_rpc_keys_must_be_distinct_and_not_authorize_other_endpoints(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_FILES_RPC_KEY", "b" * 64)
    monkeypatch.setenv("SIMPLECHAT_TRANSCRIPTION_RPC_KEY", "c" * 64)
    for invalid in ("", "short", "a" * 64, "b" * 64, "c" * 64, "p " * 32):
        monkeypatch.setenv("SIMPLECHAT_TRANSCRIPTION_RESOLVE_RPC_KEY", invalid)
        with pytest.raises(ValueError):
            transport.configure_transcription()
    monkeypatch.setenv("SIMPLECHAT_TRANSCRIPTION_RESOLVE_RPC_KEY", "d" * 64)
    transport.configure_transcription()


async def test_long_poll_rechecks_on_commit_and_when_delayed_retry_becomes_due():
    queue = voice_jobs.VoiceJobs(Mock())
    expected = {"job_id": uuid4(), "lease": uuid4()}
    for delay in (20, 0.001):
        queue._take = AsyncMock(side_effect=[(None, delay), (expected, 0)])
        waiting = asyncio.create_task(queue.claim(AsyncMock(return_value=False)))
        await asyncio.sleep(0)
        if delay == 20:
            queue.ready.set()
        assert await asyncio.wait_for(waiting, 1) == expected
        assert queue._take.await_count == 2


async def test_abandoned_long_poll_does_not_consume_the_next_lease():
    queue = voice_jobs.VoiceJobs(Mock())
    queue._take = AsyncMock(return_value=(None, 20))
    receive = AsyncMock(side_effect=[{}, {"type": "http.disconnect"}])
    request = Request(scope={"type": "http"}, receive=receive)
    waiting = asyncio.create_task(queue.claim(request.is_disconnected))
    await asyncio.sleep(0)
    queue.ready.set()
    assert await asyncio.wait_for(waiting, 1) is None
    queue._take.assert_awaited_once()
    assert queue.ready.is_set()


def test_repeated_deferral_cannot_bypass_queue_deadline():
    now = datetime.now(UTC)
    job = VoiceTranscriptionRow(
        state="running",
        job_id=uuid4(),
        created_at=now - voice_jobs.WAIT,
        lease=uuid4(),
        account_id=uuid4(),
        membership_id=uuid4(),
        attempts=1,
    )
    voice_jobs._retry(job, now, deferred=True)
    assert job.state == "failed" and job.failure == "temporary"
    assert job.attempts == 0 and job.expires_at == now + timedelta(hours=1)
    assert job.lease is job.account_id is job.membership_id is None


def test_cached_text_never_follows_a_new_asset_model_or_ttl():
    now = datetime.now(UTC)
    job = VoiceTranscriptionRow(
        state="ready",
        asset_id=uuid4(),
        transcript="private",
        model=voice_jobs.MODEL,
        expires_at=now + timedelta(days=7),
    )
    audio = voice_jobs.Audio(job.asset_id, 1024)
    assert voice_jobs._view(job, audio, now) == {"state": "ready", "text": "private"}
    assert voice_jobs._view(job, audio, job.expires_at) == {"state": "absent"}
    assert voice_jobs._view(job, voice_jobs.Audio(uuid4(), 1024), now) == {"state": "absent"}
    job.model = "old"
    assert voice_jobs._view(job, audio, now) == {"state": "absent"}
