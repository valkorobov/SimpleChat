"""Use real sessions, Go Chat Write, Chat RPC and PostgreSQL. Only the recognizer is simulated."""

import asyncio
import os
import secrets
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from simplechat.bootstrap import voice_jobs
from simplechat.bootstrap.voice_jobs import VoiceJobs
from tests.integration import test_api
from tests.integration.test_api import auth, open_direct
from tests.integration.test_forwarding import forward
from tests.integration.test_groups import account, group, items, join, membership

pytestmark = pytest.mark.integration
api = test_api.api
users = test_api.users
admin = test_api.admin


@pytest.fixture(autouse=True)
def configured(monkeypatch, request):
    server, local = getattr(request, "param", ("1", "0"))
    monkeypatch.setenv("SIMPLECHAT_VOICE_TRANSCRIPTION", server)
    monkeypatch.setenv("SIMPLECHAT_LOCAL_TRANSCRIPTION", local)
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    monkeypatch.setenv("SIMPLECHAT_FORWARDING", "1")
    monkeypatch.setenv("SIMPLECHAT_TRANSCRIPTION_RPC_KEY", secrets.token_hex(32))
    monkeypatch.setenv("SIMPLECHAT_TRANSCRIPTION_RESOLVE_RPC_KEY", secrets.token_hex(32))
    monkeypatch.delenv("SIMPLECHAT_VOICE_MESSAGES", raising=False)


@pytest.fixture
async def worker(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.apps["chat"]),
        base_url="http://chat/internal/transcription/",
    ) as client:

        async def rpc(method, payload, expected=204, *, key=None):
            if key is None:
                key = (
                    "TRANSCRIPTION_RESOLVE_RPC_KEY"
                    if method == "resolve"
                    else "TRANSCRIPTION_RPC_KEY"
                )
            response = await asyncio.wait_for(
                client.post(
                    method,
                    json=payload,
                    headers={"X-Internal-Token": os.environ["SIMPLECHAT_" + key]},
                ),
                4,
            )
            assert response.status_code == expected, response.text
            if expected != 204:
                return response.json()

        yield rpc


async def voice(chat_admin, api, actor, chat, kind="voice"):
    # Seed only the canonical output of Media, then bind with an actual write.
    asset = uuid4()
    await chat_admin.execute(
        """
        INSERT INTO media_assets(id,upload_id,owner_id,chat_id,membership_id,name,kind,
            size,mime,status,created_at,available_at,content_type,content_size,
            has_preview,input_removed,removed,duration,waveform)
        SELECT $1,gen_random_uuid(),account_id,chat_id,id,'sample',$2::varchar,
            1024,'audio/mp4','ready',now(),now(),'audio/mp4',1024,false,true,false,1.5,
            CASE WHEN $2::varchar='voice' THEN to_jsonb(array_fill(8,ARRAY[48])) END
        FROM memberships WHERE id=$3
    """,
        asset,
        kind,
        UUID(chat["membership_id"]),
    )
    payload = {"kind": kind, "asset_id": str(asset), "client_message_id": str(uuid4())}
    response = await api.post(
        f"chats/{chat['chat_id']}/messages", headers=membership(actor, chat), json=payload
    )
    message = response.raise_for_status().json()["message_id"]
    return f"messages/{message}/transcription", asset


@pytest.mark.parametrize("configured", [("0", "1")], indirect=True)
async def test_local_only_checks_access_without_queue_or_server_result(
    api, users, admin, chat_admin, worker
):
    alice, bob = users
    chat = await group(api, alice)
    member = membership(bob, await join(api, alice, chat, bob))
    path, _ = await voice(chat_admin, api, alice, chat)
    caps = (await api.get("chats", headers=auth(bob))).json()["capabilities"]
    assert caps["local_voice_transcription"] and "voice_transcription" not in caps
    check = await api.get(path, headers=member)
    assert check.status_code == 200 and check.json() == {"state": "absent"}
    assert check.headers["cache-control"] == "private, no-store"
    assert (await api.get(path, headers=membership(admin, chat))).status_code == 404
    assert (await api.get(path, headers=membership(bob, chat))).status_code == 409
    assert (await api.get(path, headers=auth(bob))).status_code == 422
    assert (await api.post(path, headers=member, json={})).status_code == 404
    await worker("claim", {}, 404)
    assert not await chat_admin.fetchval("SELECT count(*) FROM voice_transcriptions")
    owner = membership(alice, chat)
    assert (await api.delete(path.removesuffix("/transcription"), headers=owner)).status_code == 200
    assert (await api.get(path, headers=member)).status_code == 404


@pytest.mark.parametrize("configured", [("1", "0"), ("1", "1")], indirect=True)
async def test_two_readers_share_one_job_without_disclosing_requester_or_changing_chat(
    api, users, admin, chat_admin, worker, monkeypatch
):
    alice, bob = users
    chat = await group(api, alice)
    owner = membership(alice, chat)
    member = membership(bob, await join(api, alice, chat, bob))
    path, asset = await voice(chat_admin, api, alice, chat)
    caps = (await api.get("chats", headers=auth(bob))).json()["capabilities"]
    assert caps["voice_transcription"] and "voice_messages" not in caps
    assert caps.get("local_voice_transcription", False) == (
        os.environ["SIMPLECHAT_LOCAL_TRANSCRIPTION"] == "1"
    )
    history = f"chats/{chat['chat_id']}/messages"
    before = (await api.get(history, headers=member)).json()
    assert (await api.get(path, headers=member)).json() == {"state": "absent"}
    assert (await api.post(path, headers=member, json={"asset_id": str(asset)})).status_code == 422
    assert (await api.post(path, headers=member, json={"text": "Подмена"})).status_code == 422
    assert (await api.post(path + "?model=other", headers=member, json={})).status_code == 422
    duplicate = [*member.items(), ("X-Membership-Id", str(uuid4()))]
    assert (await api.get(path, headers=duplicate)).status_code == 422
    assert (await api.get(path, headers=auth(bob))).status_code == 422
    assert (await api.get(path, headers=membership(admin, chat))).status_code == 404
    assert (await api.post(path, headers=membership(bob, chat), json={})).status_code == 409
    assert (await api.post("/internal/transcription/claim", json={})).status_code == 404

    posts = await asyncio.gather(
        *(api.post(path, headers=h, json={}) for h in (member, owner, owner))
    )
    for response in posts:
        assert response.status_code == 202
        assert response.json() == {"state": "queued", "poll_after_ms": 4000}
    assert await chat_admin.fetchval("SELECT count(*) FROM voice_transcriptions") == 1
    await worker("claim", {}, 403, key="INTERNAL_TOKEN")
    grant = await worker("claim", {}, 200)
    assert (await api.get(path, headers=owner)).json()["state"] == "running"
    assert (await api.post(path, headers=member, json={})).status_code == 202
    await worker("renew", grant)
    await worker("resolve", grant, 403, key="TRANSCRIPTION_RPC_KEY")
    await worker("resolve", grant | {"lease": str(uuid4())}, 404)
    assert await worker("resolve", grant, 200) == {"key": f"objects/{asset}/content", "size": 1024}
    await worker("finish", grant | {"text": "Подмена"}, 403, key="TRANSCRIPTION_RESOLVE_RPC_KEY")
    await worker("finish", grant | {"text": "Подмена", "error": "temporary"}, 422)
    answer = {"text": "Запись у входа"}
    await worker("finish", grant | answer)
    await worker("finish", grant | answer)
    await worker("finish", grant | {"text": "Подмена"}, 404)
    await worker("resolve", grant, 404)
    assert await chat_admin.fetchval("""
        SELECT account_id IS NULL AND membership_id IS NULL AND lease IS NULL AND lease_until IS NULL
        FROM voice_transcriptions WHERE state='ready'
    """)
    for result in (
        await api.get(path, headers=owner),
        await api.post(path, headers=member, json={}),
    ):
        assert result.status_code == 200 and result.json() == {"state": "ready", **answer}
        assert result.headers["cache-control"] == "private, no-store"
    assert (await api.get(history, headers=member)).json() == before
    assert (await api.post(path, headers=membership(admin, chat), json={})).status_code == 404
    monkeypatch.setenv("SIMPLECHAT_VOICE_TRANSCRIPTION", "0")
    monkeypatch.setenv("SIMPLECHAT_LOCAL_TRANSCRIPTION", "1")
    assert (await api.get(path, headers=member)).json() == {"state": "absent"}
    assert (await api.post(path, headers=member, json={})).status_code == 404
    monkeypatch.setenv("SIMPLECHAT_LOCAL_TRANSCRIPTION", "0")
    assert (await api.get(path, headers=member)).status_code == 404
    monkeypatch.setenv("SIMPLECHAT_VOICE_TRANSCRIPTION", "1")
    assert (await api.delete(path.removesuffix("/transcription"), headers=owner)).status_code == 200
    assert (await api.get(path, headers=member)).status_code == 404
    assert not await chat_admin.fetchval("SELECT count(*) FROM voice_transcriptions")


async def test_exclusion_rejoin_and_tombstone_fence_late_results(api, users, chat_admin, worker):
    alice, bob = users
    chat = await group(api, alice)
    owner = membership(alice, chat)
    old = membership(bob, await join(api, alice, chat, bob))
    path, _ = await voice(chat_admin, api, alice, chat)
    assert (await api.post(path, headers=old, json={})).status_code == 202
    grant = await worker("claim", {}, 200)
    removed = await api.delete(f"chats/{chat['chat_id']}/members/{account(bob)}", headers=owner)
    assert removed.status_code == 204
    assert (await api.get(path, headers=old)).status_code == 404
    await worker("finish", grant | {"text": "Опоздал"}, 404)
    await worker("renew", grant, 404)
    current = membership(bob, await join(api, alice, chat, bob))
    assert (await api.get(path, headers=old)).status_code == 409
    assert (await api.get(path, headers=current)).json() == {"state": "absent"}
    assert (await api.post(path, headers=owner, json={})).status_code == 202
    grant = await worker("claim", {}, 200)
    assert (await api.delete(path.removesuffix("/transcription"), headers=owner)).status_code == 200
    await worker("finish", grant | {"text": "Опоздал"}, 404)
    assert not await chat_admin.fetchval("SELECT count(*) FROM voice_transcriptions")


async def test_read_only_history_and_forwarded_copy_survive_independently(
    api, users, chat_admin, worker
):
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    owner = membership(alice, direct)
    recipient = membership(bob, await open_direct(api, bob, alice))
    path, asset = await voice(chat_admin, api, alice, direct)
    block = f"blocks/{account(alice)}"
    assert (await api.put(block, headers=auth(bob))).status_code == 204
    assert (await api.post(path, headers=recipient, json={})).status_code == 202
    grant = await worker("claim", {}, 200)
    await worker("finish", grant | {"text": "Первая запись"})
    assert (await api.get(path, headers=owner)).json()["text"] == "Первая запись"
    assert (await api.delete(block, headers=auth(bob))).status_code == 204

    target = await group(api, alice)
    member = membership(alice, target)
    original = (await items(api, alice, f"chats/{direct['chat_id']}/messages"))[0]
    request = forward(direct, original)
    to = f"chats/{target['chat_id']}/messages"
    assert (await api.post(to, headers=member, json=request)).status_code == 202
    # Simulate the object copy by Media, preserving the actual Go forwarding path.
    await chat_admin.execute("UPDATE media_assets SET status='ready' WHERE copy_from=$1", asset)
    copy = (await api.post(to, headers=member, json=request)).raise_for_status().json()
    copied = f"messages/{copy['message_id']}/transcription"
    assert (await api.get(copied, headers=member)).json() == {"state": "absent"}
    assert (await api.post(copied, headers=member, json={})).status_code == 202
    grant = await worker("claim", {}, 200)
    assert (await api.delete(path.removesuffix("/transcription"), headers=owner)).status_code == 200
    await worker("finish", grant | {"text": "Вторая запись"})
    assert (await api.get(copied, headers=member)).json()["text"] == "Вторая запись"
    assert (await api.get(copied, headers=recipient)).status_code == 404
    close = await api.post(f"chats/{target['chat_id']}/close", headers=member)
    assert close.status_code == 204
    assert (await api.get(copied, headers=member)).status_code == 404


async def test_quota_retry_expiry_and_rollback(api, users, chat_admin, worker, engine):
    alice, bob = users
    saved = (await api.post("chats/saved", headers=auth(alice))).raise_for_status().json()
    owner = membership(alice, saved)
    ordinary, _ = await voice(chat_admin, api, alice, saved, "file")
    assert (await api.post(ordinary, headers=owner, json={})).status_code == 404
    paths = [(await voice(chat_admin, api, alice, saved))[0] for _ in range(3)]
    assert (await api.post(paths[0], headers=membership(bob, saved), json={})).status_code == 404
    requests = await asyncio.gather(*(api.post(path, headers=owner, json={}) for path in paths))
    assert sorted(response.status_code for response in requests) == [202, 202, 429]
    first = await chat_admin.fetchval(
        "SELECT message_id FROM voice_transcriptions ORDER BY created_at LIMIT 1"
    )
    path = f"messages/{first}/transcription"
    assert (await api.post(path, headers=owner, json={})).status_code == 202
    grant = await worker("claim", {}, 200)
    await worker("finish", grant | {"error": "deferred"})
    assert (
        await chat_admin.fetchval(
            "SELECT attempts FROM voice_transcriptions WHERE message_id=$1", first
        )
        == 0
    )
    second = await worker("claim", {}, 200)
    await worker("finish", second | {"text": "  "})
    assert (
        await chat_admin.fetchval(
            "SELECT count(*) FROM voice_transcriptions WHERE state='no_speech'"
        )
        == 1
    )
    await chat_admin.execute("UPDATE voice_transcriptions SET available_at=now()")
    stale = await worker("claim", {}, 200)
    await chat_admin.execute(
        "UPDATE voice_transcriptions SET lease_until=now() WHERE state='running'"
    )
    await worker("finish", stale | {"text": "Опоздал"}, 404)
    queue = VoiceJobs(async_sessionmaker(engine, expire_on_commit=False))
    assert (await queue._take())[0] is None
    await chat_admin.execute("UPDATE voice_transcriptions SET available_at=now()")
    last = await worker("claim", {}, 200)
    assert stale["lease"] != last["lease"]
    await worker("finish", stale | {"text": "Опоздал"}, 404)
    await worker("finish", last | {"error": "temporary"})
    failed = (await api.get(path, headers=owner)).json()
    assert failed["state"] == "failed" and failed["retryable"]
    retry = {"retry_of": failed["retry_of"]}
    assert (await api.post(path, headers=owner, json=retry)).status_code == 429
    await chat_admin.execute(
        "UPDATE voice_transcriptions SET finished_at=now()-interval '1 minute'"
    )
    results = await asyncio.gather(*(api.post(path, headers=owner, json=retry) for _ in range(2)))
    assert all(r.status_code == 202 for r in results)
    assert (
        await chat_admin.fetchval("SELECT attempts FROM voice_transcriptions WHERE state='queued'")
        == 0
    )
    await chat_admin.execute(
        "UPDATE voice_transcriptions SET expires_at=now()-interval '1 minute' WHERE state='queued'"
    )
    timeout = (await api.get(path, headers=owner)).json()
    assert timeout["state"] == "failed" and timeout["retry_of"] != retry["retry_of"]
    retry = {"retry_of": timeout["retry_of"]}
    assert (await api.post(path, headers=owner, json=retry)).status_code == 202
    await queue.disable()
    await chat_admin.execute("UPDATE voice_transcriptions SET expires_at=now()")
    async with queue.database.begin() as db:
        await voice_jobs.cleanup(db, disabled=True)
    assert not await chat_admin.fetchval("SELECT count(*) FROM voice_transcriptions")
