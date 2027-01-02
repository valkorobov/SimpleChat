"""Verify encrypted DLQ replay on the throwaway Realtime project."""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from failures import require
from storage_guard import verify_project

# Publish the Go fixture's bytes verbatim, including authenticated metadata.
PUBLISH = """
import asyncio, os, sys
from aiokafka import AIOKafkaProducer
from simplechat.bootstrap.dead_letters import TOPIC, Letter

async def publish():
    encoded = sys.argv[1]
    envelope = Letter.model_validate_json(encoded)
    async with AIOKafkaProducer(bootstrap_servers=os.environ["SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS"]) as client:
        ack = await client.send_and_wait(TOPIC, encoded.encode(), key=envelope.source.identifier())
        print(ack.partition, ack.offset)

asyncio.run(publish())
"""


async def seed(stack, room):
    verify_project(stack)
    result = await asyncio.to_thread(
        subprocess.run,
        [
            "go",
            "test",
            "-count=1",
            "-v",
            "-tags=realtimecheck",
            "-run=^TestReplayFixture$",
            "./internal/events",
        ],
        env=os.environ
        | {
            "LOAD_REALTIME_ROOM": room,
            "LOAD_REALTIME_KEY": stack.env["SIMPLECHAT_REALTIME_DLQ_KEY"],
        },
        cwd=stack.backend / "realtime-go",
        text=True,
        capture_output=True,
        check=True,
        timeout=120,
    )
    encoded = next(row[8:] for row in result.stdout.splitlines() if row.startswith("fixture="))
    result = await stack.compose("exec", "-T", "identity", "python", "-c", PUBLISH, encoded)
    partition, offset = result.split()
    require(partition.isdigit() and offset.isdigit(), "Missing dead letter")
    return partition, offset


async def replay(stack, position):
    verify_project(stack)
    # Route the real launcher to precisely this existing test service and
    # isolate it from backend/.env. Neither command starts any containers.
    with TemporaryDirectory() as work:
        root = Path(work)
        shutil.copy(stack.backend.parent / "simplechat", root)
        (root / "backend").mkdir()
        (root / "backend/compose.yaml").write_text(
            f"name: {stack.name}\nservices:\n  realtime:\n    image: {stack.name}-realtime-go:local\n"
        )
        env = {k: v for k, v in stack.env.items() if not k.startswith("SIMPLECHAT_")}
        for action in ("show", "replay"):
            result = await asyncio.to_thread(
                subprocess.run,
                ["./simplechat", "dlq", action, "realtime.v1", *position],
                env=env,
                cwd=root,
                text=True,
                capture_output=True,
                timeout=45,
                check=True,
            )
            header, *more = result.stdout.splitlines()
            payload = json.loads(header)
            require(
                set(payload) == {"action", "source"}
                and payload["action"] == action
                and payload["source"]["group"] == "realtime.v1"
                and payload["source"]["offset"] == 14,
                "Unexpected DLQ metadata",
            )
            require(
                more == (["Replayed or already applied"] if action == "replay" else []),
                "Unexpected CLI output",
            )
