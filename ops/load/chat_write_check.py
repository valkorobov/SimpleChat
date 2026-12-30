"""Cross-check Chat Write through Caddy, with synthetic accounts and no external push."""

import argparse
import asyncio
import json
import os
from collections import defaultdict
from pathlib import Path
from time import perf_counter as clock
from uuid import uuid4

import host_guard
import httpx
import websockets
from admission import capture, delta
from failures import stopped, until
from fixture import environment
from read_metrics import host_window
from reads import download, require, seed_files
from run import summary

GO = "chat-write"
PYTHON = "chat"


def command(kind, **fields):
    return {"kind": kind, "client_message_id": str(uuid4()), **fields}


class Pilot:
    def __init__(self, stack, http, data):
        self.stack = stack
        self.http = http
        self.db = stack.databases["chat"]
        self.headers, self.chats, _, self.members = data
        self.timings = defaultdict(list)

    def actor(self, chat=1, user=200):
        return self.headers[user] | {"X-Membership-Id": str(self.members[chat, user])}

    async def switch(self, send, actions):
        self.stack.env.update(
            SIMPLECHAT_CHAT_WRITE_OWNER=send, SIMPLECHAT_CHAT_ACTIONS_OWNER=actions
        )
        await self.stack.compose("up", "-d", "--wait", "--no-deps", "api")
        await self.stack.verify_writer()

    async def post(self, payload, chat=1, user=200, *, status=201):
        owner = self.stack.env["SIMPLECHAT_CHAT_WRITE_OWNER"]
        start = clock()
        response = await self.http.post(
            f"/v1/chats/{self.chats[chat]}/messages",
            headers=self.actor(chat, user),
            json=payload,
        )
        self.timings[f"{owner}.{payload['kind']}.{response.status_code}"].append(clock() - start)
        require(
            response.status_code == status,
            f"{owner} {payload['kind']}: {response.status_code}, expected {status}",
        )
        return response.json() if status != 503 else None

    async def clock_offset(self):
        # The Docker VM and generator clocks can differ. The best round
        # trip bounds the uncertainty of the midpoint estimate.
        samples = []
        for _ in range(7):
            start = clock()
            server = await self.db.fetchval("SELECT extract(epoch FROM clock_timestamp())::float8")
            end = clock()
            samples.append((end - start, server - (start + end) / 2))
        return min(samples)

    async def wss(self, endpoint, tls):
        # The publisher deletes rows only after Kafka acknowledges the batch.
        # This upper bound includes the return trip to PostgreSQL.
        ack = asyncio.Queue()

        def observed(conn, pid, channel, value):
            ack.put_nowait(json.loads(value))

        await self.db.execute("""
          CREATE FUNCTION observe_chat_ack() RETURNS trigger LANGUAGE plpgsql AS $$
          BEGIN
            PERFORM pg_notify('probe_chat_ack',json_build_object(
                'id',OLD.payload->>'entity_id','at',extract(epoch FROM clock_timestamp()))::text);
            RETURN OLD;
          END $$;
          CREATE TRIGGER observe_chat_ack AFTER DELETE ON service_outbox
          FOR EACH ROW WHEN (OLD.kind='chat.changed') EXECUTE FUNCTION observe_chat_ack()
        """)
        await self.db.add_listener("probe_chat_ack", observed)
        try:
            return await self.measure_delivery(endpoint, tls, ack)
        finally:
            await self.db.remove_listener("probe_chat_ack", observed)
            await self.db.execute(
                "DROP TRIGGER observe_chat_ack ON service_outbox; DROP FUNCTION observe_chat_ack()"
            )

    async def measure_delivery(self, endpoint, tls, ack):
        ticket = await self.http.post("/v1/sessions/ws-tickets", headers=self.headers[201])
        async with websockets.connect(
            f"wss://{endpoint}/v1/events",
            ssl=tls,
            proxy=None,
            additional_headers={"X-SimpleChat-Client": "ios"},
        ) as ws:
            await ws.send(json.dumps({"ticket": ticket.raise_for_status().json()["ticket"]}))
            require(
                json.loads(await asyncio.wait_for(ws.recv(), 12))["type"] == "ready",
                "WSS handshake",
            )
            rtt, offset = await self.clock_offset()
            await asyncio.sleep(1)
            start = clock()
            row = await self.post(command("text", text="First after idle"))
            response_at = clock()
            async with asyncio.timeout(30):
                while True:
                    event = json.loads(await ws.recv())
                    if event["type"] == "ping":
                        await ws.send('{"v":1,"type":"pong"}')
                    if event["type"] == "chat.changed" and event["chat_id"] == self.chats[1]:
                        require(
                            int(event["last_event_seq"]) >= int(row["created_seq"]),
                            "Stale WSS",
                        )
                        now = clock()
                        while (observed := await ack.get())["id"] != row["message_id"]:
                            pass
                        commit = await self.db.fetchval(
                            """
                            SELECT extract(epoch FROM pg_xact_commit_timestamp(xmin))::float8
                            FROM messages WHERE id=$1
                        """,
                            row["message_id"],
                        )
                        require(
                            commit is not None and observed["at"] >= commit,
                            "Invalid delivery timing",
                        )
                        return {
                            "commit_to_outbox_ack_ms": round(1000 * (observed["at"] - commit), 2),
                            "commit_to_observation_ms": round(1000 * (now + offset - commit), 2),
                            "clock_probe_rtt_ms": round(1000 * rtt, 2),
                            "send_to_hint_ms": round(1000 * (now - start), 2),
                            "response_to_observation_ms": round(1000 * (now - response_at), 2),
                        }

    async def mixed(self):
        # The file below uses a real MinIO object. Other media use prepared
        # metadata, so this test isolates binding from transcoding and scanning.
        asset_commands = []
        for kind, mime in (
            ("photo", "image/jpeg"),
            ("video", "video/mp4"),
            ("voice", "audio/mp4"),
        ):
            asset = uuid4()
            await self.db.execute(
                """
                INSERT INTO media_assets(id,upload_id,owner_id,chat_id,membership_id,name,kind,
                    size,mime,status,created_at,available_at,content_type,content_size,
                    has_preview,input_removed,removed,duration,waveform)
                SELECT $1,gen_random_uuid(),account_id,chat_id,id,'sample',$2::varchar,1024,$3,
                    'ready',now(),now(),$3,1024,false,true,false,1.5,
                    CASE WHEN $2::varchar='voice' THEN to_jsonb(array_fill(8,ARRAY[48])) END
                FROM memberships WHERE id=$4
            """,
                asset,
                kind,
                mime,
                self.members[1, 200],
            )
            payload = command(kind, asset_id=str(asset))
            if kind != "voice":
                payload["caption"] = "Example"
            row = await self.post(payload)
            require(row["attachment"]["asset_id"] == str(asset), "Wrong attachment")
            if kind == "voice":
                require(
                    row["kind"] == "file" and row["attachment"]["voice"],
                    "Voice metadata",
                )
            asset_commands.append((payload, row))

        target = await self.db.fetchval(
            "SELECT account_id FROM chat_profiles WHERE username='load0001'"
        )
        mention = command(
            "text",
            text="👏\r\n@load0001",
            mentions=[{"account_id": str(target), "start": 2, "end": 11}],
        )
        mentioned = await self.post(mention, 0, 0)
        require(
            mentioned["text"] == "👏\n@load0001" and mentioned["mentions"] == mention["mentions"],
            "Mention",
        )
        text = command("text", text="Synthetic")
        row = await self.post(text)
        sticker = command("sticker", sticker_id="sun", reply_to_message_id=row["message_id"])
        answer = await self.post(sticker)
        require(answer["reply_to"]["message_id"] == row["message_id"], "Reply")
        files, _ = await seed_files(
            self.db,
            self.stack,
            self.http,
            (self.headers, self.chats, None, self.members),
            sizes=(1,),
        )
        source_path, size, digest = files[1]
        copy = command(
            "forward",
            source_chat_id=self.chats[1],
            source_membership_id=str(self.members[1, 200]),
            source_message_id=source_path.split("/")[-2],
            source_content_version=1,
        )
        first = await self.post(copy, chat=51, status=202)
        require(
            first == {"status": "preparing", "retry_after_ms": 1200},
            "Forward not pending",
        )
        await self.post(text | {"client_message_id": copy["client_message_id"]}, status=409)
        return asset_commands + [(text, row), (sticker, answer)], copy, size, digest

    async def replay(self, batch):
        commands, copy, size, digest = batch
        for payload, original in commands:
            require(
                await self.post(payload, status=200) == original,
                "Retry changed across owners",
            )
        # No client-side recreation of the media copy on a new owner.
        async with asyncio.timeout(45):
            while not await self.db.fetchval(  # noqa: ASYNC110 - Media commits independently
                "SELECT EXISTS(SELECT FROM media_assets WHERE forward_key=$1 AND status='ready')",
                copy["client_message_id"],
            ):
                await asyncio.sleep(0.25)
        forwarded = await self.post(copy, chat=51)
        require(
            await self.post(copy, chat=51, status=200) == forwarded,
            "Replay of completed forward",
        )
        await download(
            self.http,
            self.headers[200],
            (f"/v1/messages/{forwarded['message_id']}/attachment", size, digest),
        )

    async def interrupt_write(self, payload, failure):
        # Freeze the transaction after the INSERT, before the journal append.
        # Only the disposable project has a connection to this fresh chat_db.
        async def blocked():
            # pg_stat_activity otherwise keeps the snapshot from before
            # the request for the entire transaction holding the test lock.
            await self.db.execute("SELECT pg_stat_clear_snapshot()")
            return await self.db.fetchval("""
                SELECT pid FROM pg_locks JOIN pg_stat_activity USING(pid)
                 WHERE relation='chat_events'::regclass AND NOT granted
                   AND datname=current_database() AND usename='sc_chat_write'
                   AND pg_backend_pid()=ANY(pg_blocking_pids(pid))
            """)

        print(f"Interrupting {failure} before commit", flush=True)
        async with asyncio.TaskGroup() as tasks, self.db.transaction():
            await self.db.execute("LOCK TABLE chat_events IN SHARE MODE")
            tasks.create_task(self.post(payload, status=503))
            async with asyncio.timeout(10):
                pid = await until(blocked)
            if failure == "postgres":
                require(
                    await self.db.fetchval("SELECT pg_terminate_backend($1)", pid),
                    "Could not interrupt the test writer connection",
                )
            else:
                await self.stack.compose("kill", GO)
        if failure == "process":
            await self.stack.compose("start", "--wait", GO)

    async def lost_response(self, payload, tls):
        # Do not let an HTTP library consume the response. Observe the commit
        # independently, then drop the socket without reading the server's reply.
        request = self.http.build_request(
            "POST",
            f"/v1/chats/{self.chats[1]}/messages",
            headers=self.actor(),
            json=payload,
        )
        _, stream = await asyncio.open_connection(request.url.host, request.url.port, ssl=tls)
        try:
            stream.write(b"POST " + request.url.raw_path + b" HTTP/1.1\r\n")
            for name, value in request.headers.raw:
                stream.write(name + b": " + value + b"\r\n")
            stream.write(b"\r\n" + request.content)
            await stream.drain()

            async def committed():
                return await self.db.fetchval(
                    "SELECT id::text FROM messages WHERE client_message_id=$1",
                    payload["client_message_id"],
                )

            async with asyncio.timeout(15):
                return await until(committed)
        finally:
            stream.transport.abort()

    async def interrupted(self, tls):
        before = await self.db.fetchval(
            "SELECT last_event_seq FROM chats WHERE id=$1", self.chats[1]
        )
        payload = command("text", text="Retry after interruption")
        async with stopped(self.stack, "identity"):
            await self.post(payload, status=503)
        for failure in ("postgres", "process"):
            await self.interrupt_write(payload, failure)
        require(
            await self.db.fetchval("SELECT last_event_seq FROM chats WHERE id=$1", self.chats[1])
            == before,
            "Failed send consumed an event sequence",
        )
        original = await self.lost_response(payload, tls)
        await self.switch(PYTHON, PYTHON)
        async with stopped(self.stack, GO):
            replay = await self.post(payload, status=200)
            require(replay["message_id"] == original, "Unknown commit replayed as a new message")
            require(replay["created_seq"] == str(before + 1), "Replay consumed another sequence")
        await self.switch(GO, GO)
        require(await self.post(payload, status=200) == replay, "Restart changed a receipt")
        return {"identity": 503, "database": 503, "process": 503, "replay": [200, 200]}

    async def interrupted_publisher(self):
        # Hold DELETE after broker ACK, while the consumer can already see
        # the event. A restart must publish the same event ID a second time.
        await self.db.execute("""
            CREATE FUNCTION hold_ack() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
              PERFORM pg_advisory_xact_lock(7035,811);
              RETURN OLD;
            END $$;
            CREATE TRIGGER hold_ack BEFORE DELETE ON service_outbox
              FOR EACH ROW WHEN (OLD.kind='push.message') EXECUTE FUNCTION hold_ack();
            SELECT pg_advisory_lock(7035,811)
        """)
        try:
            message = await self.post(command("text", text="Publisher restart"))
            pid = await until(
                lambda: self.db.fetchval("""
                    SELECT pid FROM pg_locks WHERE locktype='advisory'
                      AND classid=7035 AND objid=811 AND NOT granted
                """)
            )
            push = await self.db.fetchval(
                """SELECT event_id FROM service_outbox WHERE kind='push.message'
                   AND payload->>'message_id'=$1""",
                message["message_id"],
            )
            require(push, "Missing pending notification")
            inbox = self.stack.databases["notifications"]
            query = "SELECT count(*) FROM service_inbox WHERE consumer='notifications.v1' AND event_id=$1"
            await until(lambda: inbox.fetchval(query, push))
            await self.stack.compose("kill", PYTHON)
            # The backend may still be asleep on our lock after its client died.
            await self.db.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid=$1 AND datname=current_database()",
                pid,
            )
        finally:
            await self.db.execute("""
                SELECT pg_advisory_unlock(7035,811);
                DROP TRIGGER hold_ack ON service_outbox;
                DROP FUNCTION hold_ack()
            """)
        require(
            await self.db.fetchval(
                "SELECT EXISTS(SELECT FROM service_outbox WHERE event_id=$1)", push
            ),
            "Publisher committed the delete before process exit",
        )
        await self.stack.compose("start", "--wait", PYTHON)
        await until(
            lambda: self.db.fetchval(
                "SELECT NOT EXISTS(SELECT FROM service_outbox WHERE event_id=$1)", push
            )
        )
        queues = await self.stack.drain()
        require(not any(queues["lag"].values()), "Incomplete notification replay")
        require(await inbox.fetchval(query, push) == 1, "Duplicate notification after replay")
        return {"ack_before_restart": True, "inbox_rows_after_replay": 1}

    async def matrix(self, send, actions):
        await self.switch(send, actions)
        py_before, before = await capture(self.stack)
        # Race the same key and verify the winning row can be edited by either owner.
        payload = command("text", text="Race")
        path = f"/v1/chats/{self.chats[1]}/messages"
        first, second = await asyncio.gather(
            *(self.http.post(path, headers=self.actor(), json=payload) for _ in range(2))
        )
        require(
            sorted([first.status_code, second.status_code]) == [200, 201]
            and first.json() == second.json(),
            "Concurrent replay",
        )
        message = "/v1/messages/" + first.json()["message_id"]
        edit = {"expected_version": 1, "text": "Changed"}
        changed = (
            (await self.http.patch(message, headers=self.actor(), json=edit))
            .raise_for_status()
            .json()
        )
        conflict = await self.http.patch(message, headers=self.actor(), json=edit)
        require(
            conflict.status_code == 409 and conflict.json()["current"] == changed,
            "Edit conflict",
        )
        reaction = message + "/reactions/heart"
        reacted = (
            (await self.http.put(reaction, headers=self.actor(user=201))).raise_for_status().json()
        )
        require(
            reacted["reactions"] == [{"emoji_id": "heart", "count": 1, "mine": True}],
            "Reaction",
        )
        removed = (
            (await self.http.delete(reaction, headers=self.actor(user=201)))
            .raise_for_status()
            .json()
        )
        require(not removed["reactions"], "Reaction remained")
        deleted = (await self.http.delete(message, headers=self.actor())).raise_for_status().json()
        require(
            deleted.get("deleted_at") and await self.post(payload, status=200) == deleted,
            "Deleted replay",
        )
        py_after, after = await capture(self.stack)
        require(
            delta(py_before, py_after)["admitted"] == (3 if send == PYTHON else 0),
            "Python send route",
        )
        require(
            after["admitted"] - before["admitted"] == (3 if send == GO else 0),
            "Send route",
        )
        require(
            after["actions"] - before["actions"] == (5 if actions == GO else 0),
            "Actions route",
        )
        async with stopped(self.stack, GO):
            failed = command("text", text="Writer unavailable")
            await self.post(failed, status=503 if send == GO else 201)
            result = await self.http.delete(message, headers=self.actor())
            require(
                result.status_code == (503 if actions == GO else 200),
                "Unexpected action fallback",
            )
            history = (
                (await self.http.get(path, headers=self.headers[200])).raise_for_status().json()
            )
            visible = [
                r for r in history["items"] if r["client_message_id"] == failed["client_message_id"]
            ]
            require(len(visible) == int(send == PYTHON), "Unexpected send fallback")
        await self.stack.verify_writer()
        print(
            f"Gateway send={send}, actions={actions}, outage and recovery passed",
            flush=True,
        )


async def exercise(guard):
    os.environ.update(
        LOAD_CHAT_WORKERS="1",
        LOAD_CHAT_READ="both",
        LOAD_CHAT_WRITE="all",
        LOAD_CHAT_SEND_CONCURRENCY="4",
    )
    async with (
        environment(None, inbox_mode="v1", write_features=True, admission=True) as (
            _,
            data,
            tls,
            endpoint,
            stack,
        ),
        httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=30
        ) as http,
    ):
        baseline = await host_guard.state(stack) if guard else None
        check = Pilot(stack, http, data)
        report = {
            "backend_sha256": stack.source,
            "chat_write_sha256": stack.writer_source,
            "checks": [],
        }
        async with host_window() as metrics:
            report["wss"] = await check.wss(endpoint, tls)
            go = await check.mixed()
            await check.switch(PYTHON, PYTHON)
            report["wss_python"] = await check.wss(endpoint, tls)
            await check.replay(go)
            python = await check.mixed()
            await check.switch(GO, GO)
            await check.replay(python)
        report["mixed"] = {"host": metrics}
        await host_guard.check(stack, baseline, report["mixed"])
        async with host_window() as metrics:
            report["interrupted"] = await check.interrupted(tls)
            report["publisher"] = await check.interrupted_publisher()
        report["interrupted"]["host"] = metrics
        await host_guard.check(stack, baseline, report["interrupted"])
        for send, actions in ((GO, GO), (GO, PYTHON), (PYTHON, GO), (PYTHON, PYTHON)):
            async with host_window() as metrics:
                await check.matrix(send, actions)
            phase = {"send": send, "actions": actions, "host": metrics}
            await host_guard.check(stack, baseline, phase)
            report["checks"].append(phase)
        async with asyncio.timeout(240):
            report["queues"] = await stack.drain()
        report["milliseconds"] = {name: summary(samples) for name, samples in check.timings.items()}
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guard-simplechat", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = asyncio.run(exercise(args.guard_simplechat))
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    print("Chat Write contract, cross-owner retries, actions, WSS and media checks passed")
