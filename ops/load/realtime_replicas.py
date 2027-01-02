"""Go Realtime replica loss, slow readers and reconnects in a new local fixture."""

import asyncio
import json
import os
import re
from contextlib import AsyncExitStack
from time import monotonic
from unittest.mock import patch

import httpx
import websockets
from failures import require, until
from fixture import environment
from presence_compat import account_for, redis
from read_metrics import inspect
from realtime_check import CHANNEL, CLIENT, READY, Client, closed, receive
from storage_guard import verify_project


async def assignments(stack, members):
    async def stable():
        description = await stack.compose(
            "exec",
            "-T",
            "kafka",
            "/opt/kafka/bin/kafka-consumer-groups.sh",
            "--bootstrap-server",
            "kafka:9092",
            "--describe",
            "--group",
            "realtime.v1",
        )
        result = {}
        for line in description.splitlines():
            row = line.split()
            if len(row) >= 7 and row[0] == "realtime.v1" and row[6] != "-":
                result[row[1], int(row[2])] = row[6]
        wanted = {
            (topic, i) for topic in ("identity.events.v1", "chat.events.v1") for i in range(3)
        }
        if set(result) == wanted and len(set(result.values())) == members:
            return result
        return None

    return await until(stable)


async def terminate_second(stack):
    verify_project(stack)
    ids = (await stack.compose("ps", "--status", "running", "-q", "realtime")).split()
    require(len(ids) == 2, "Expected two running replicas")
    labels = " ".join(
        '{{index .Config.Labels "com.docker.compose.' + label + '"}}'
        for label in ("project", "service", "container-number")
    )
    for cid in ids:
        require(re.fullmatch(r"[a-f0-9]{12,64}", cid), "Invalid container id")
        info = await inspect(stack, "inspect", "--type", "container", "--format", labels, cid)
        if info == f"{stack.name} realtime 2":
            await inspect(stack, "kill", cid)
            return
    raise RuntimeError("Missing second replica in disposable project")


def expected(pair, seq):
    return {
        "v": 1,
        "type": "chat.changed",
        "chat_id": pair.room,
        "last_event_seq": str(seq),
    }


async def both(pair, first, second):
    seq = await pair.send()
    for ws in (first, second):
        require(await receive(ws) == expected(pair, seq), "Missing cross-replica delivery")
    await pair.recover(seq)


async def rebalance(stack, pair):
    async with pair.live_socket(pair.left, "?typing=1", typing=True) as first:
        await stack.compose(
            "up",
            "-d",
            "--wait",
            "--no-deps",
            "--no-build",
            "--scale",
            "realtime=2",
            "realtime",
        )
        before = await assignments(stack, 2)
        # Pin the other socket to the new replica. The existing socket and all
        # ticket requests and reconnects keep going through the TLS gateway.
        address = await stack.compose("port", "--index", "2", "realtime", "8000")
        require(re.fullmatch(r"127\.0\.0\.1:[0-9]+", address), "Expected loopback replica")
        async with websockets.connect(
            f"ws://{address}/v1/events?typing=1",
            proxy=None,
            additional_headers={CLIENT: "ios"},
        ) as second:
            await second.send(await pair.ticket(pair.right))
            require(
                await receive(second) == READY | {"typing": True},
                "Replica is not ready",
            )
            await both(pair, first, second)
            command = {
                "v": 1,
                "type": "typing",
                "chat_id": pair.room,
                "membership_id": pair.sender["X-Membership-Id"],
            }
            for active in (True, False):
                await first.send(json.dumps(command | {"active": active}))
                frame = await receive(second)
                require(
                    frame["type"] == "typing"
                    and frame["active"] is active
                    and frame["chat_id"] == pair.room,
                    "Missing cross-replica typing",
                )
            start = monotonic()
            await terminate_second(stack)
            await asyncio.wait_for(second.wait_closed(), 10)
            require(second.close_code == 1006, "Expected abrupt replica loss")
            seq = await pair.send()
            sent = monotonic()
            require(
                await receive(first, 90) == expected(pair, seq),
                "Lost delivery after replica loss",
            )
            hint_seconds = monotonic() - sent
        after = await assignments(stack, 1)
        elapsed = monotonic() - start
        moved = sum(after[p] != before[p] for p in after)
        require(
            0 < moved < len(after),
            "Expected partitions transferred to the surviving member",
        )
        async with pair.live_socket(pair.right, "?typing=1", typing=True) as restored:
            await pair.recover(seq)
            await both(pair, first, restored)
        print(
            f"Kafka 2 → 1 members, {moved}/{len(after)} partitions reassigned, "
            f"recovery observed in {elapsed:.1f}s, post-send hint in {hint_seconds:.2f}s, "
            "typing and catchup passed",
            flush=True,
        )


async def slow_reader(stack, pair, stats):
    baseline = await stats()
    # With one unread frame the client pauses the receive transport. No JSON
    # pong can be sent while its application reader is stalled.
    async with (
        pair.live_socket(pair.left) as fast,
        websockets.connect(
            pair.url + "?presence=1",
            ssl=pair.tls,
            proxy=None,
            additional_headers={CLIENT: "ios"},
            max_queue=1,
            ping_interval=None,
        ) as slow,
    ):
        await slow.send(await pair.ticket(pair.right))
        require(await receive(slow) == READY | {"presence": True}, "Slow reader handshake")
        target = await account_for(stack, pair.right)
        await redis(
            stack,
            "eval",
            "for i=1,500 do redis.call('PUBLISH',ARGV[1],ARGV[2]) end",
            "0",
            CHANNEL,
            "user:" + str(target),
        )
        messages = []
        start = monotonic()
        while (await stats())["lost"] == baseline["lost"]:
            require(monotonic() - start < 30, "Unresponsive peer was not disconnected")
            seq = await pair.send()
            require(await receive(fast, 5) == expected(pair, seq), "Fast reader stalled")
            messages.append(seq)
            await asyncio.sleep(1)
        await closed(slow, 1013)
        await pair.delivery_on(fast)
        result = await stats()
        require(result["merged"] > baseline["merged"], "No personal hints merged")
        require(result["overflow"] == baseline["overflow"], "Repeated keys overflowed")
        require(
            result["lost"] == baseline["lost"] + 1 and len(messages) >= 2,
            "Unexpected missed heartbeat count",
        )
        async with pair.live_socket(pair.right) as restored:
            reply = await pair.api.get(
                pair.path + "/events",
                params={"after": messages[0] - 1, "limit": 100},
                headers=pair.right,
            )
            rows = reply.raise_for_status().json()["messages"]
            require(
                [int(row["created_seq"]) for row in rows][: len(messages)] == messages,
                "Lost or duplicated messages during catchup",
            )
            await pair.delivery_on(restored)
        print(
            f"Slow reader 1013, {len(messages)} live deliveries and HTTP catchup, "
            f"{result['merged'] - baseline['merged']} merged hints",
            flush=True,
        )


async def overflow(stack, pair, stats):
    before = await stats()
    async with pair.live_socket(pair.right) as ws:
        # Distinct synthetic keys are fanned out before ACL checks. A full
        # mailbox requires reconnect, never disclosure of unknown chats.
        await redis(
            stack,
            "eval",
            "for i=1,600 do redis.call('PUBLISH',ARGV[1],"
            "string.format('00000000-0000-4000-8000-%012d:1',i)) end",
            "0",
            CHANNEL,
        )
        try:
            await receive(ws)
        except websockets.ConnectionClosed:
            require(ws.close_code == 1013, "Full queue did not require resync")
        else:
            raise RuntimeError("Unknown chat leaked")
    after = await stats()
    require(
        after["overflow"] == before["overflow"] + 1 and after["queue_max"] == 256,
        "Incorrect mailbox bound",
    )
    async with pair.live_socket(pair.right) as restored:
        await pair.delivery_on(restored)
    print(
        "Queue reached 256 keys, closed 1013, new ticket and delivery passed",
        flush=True,
    )


async def reconnects(stack, pair, users, stats):
    async def idle():
        row = await stats()
        if row["opened"] != row["closed"]:
            return None
        fds = await stack.compose("exec", "-T", "realtime", "sh", "-c", "ls -1 /proc/1/fd | wc -l")
        return row["goroutines"], int(fds)

    samples = []
    start = await stats()
    for _ in range(4):
        async with AsyncExitStack() as lifetime:
            for user in users:
                await lifetime.enter_async_context(
                    pair.live_socket(user, "?typing=1&presence=1", typing=True, presence=True)
                )
            opened = await stats()
            require(
                opened["opened"] - opened["closed"] == len(users),
                "Wrong number of live sockets",
            )
        await asyncio.sleep(1)
        samples.append(await until(idle))
    end = await stats()
    for name in ("opened", "closed", "presence_connect", "presence_disconnect"):
        require(end[name] - start[name] == 4 * len(users), f"Unbalanced {name}")
    # Compare warm pools. Allow noise from Kafka polls, health checks and
    # idle HTTP connections, but not a task or descriptor per reconnect.
    require(
        all(last <= first + 8 for first, last in zip(samples[0], samples[-1], strict=True)),
        "Growing number of tasks or descriptors",
    )
    print(f"4 × {len(users)} WSS, idle (goroutines, FDs) {samples}", flush=True)


async def check():
    with patch.dict(
        os.environ,
        LOAD_SESSION="go",
        LOAD_CHAT_READ="both",
        LOAD_PROFILE_OWNER="profile",
    ):
        async with (
            environment(None, inbox_mode="v1", typing=True, realtime_probe=True) as (
                _,
                data,
                tls,
                endpoint,
                stack,
            ),
            httpx.AsyncClient(
                base_url="https://" + endpoint, verify=tls, timeout=15, trust_env=False
            ) as api,
            httpx.AsyncClient(trust_env=False) as http,
        ):
            verify_project(stack)
            pair = Client(data, api, tls, endpoint, 2)
            await rebalance(stack, pair)
            port = await stack.port("realtime", 8000)

            async def stats():
                reply = await http.get(
                    f"http://127.0.0.1:{port}/internal/stats",
                    headers={"X-Internal-Token": stack.env["SIMPLECHAT_INTERNAL_TOKEN"]},
                )
                return reply.raise_for_status().json()

            await slow_reader(stack, pair, stats)
            await overflow(stack, pair, stats)
            await reconnects(stack, pair, data[0][:12], stats)
            await asyncio.wait_for(stack.drain(), 90)
            print("No remaining outbox or Kafka lag", flush=True)


if __name__ == "__main__":
    asyncio.run(check())
