"""Cold, local Compose cutover for a small installation. Never restore over a live target."""

import argparse
import json
import os
import subprocess as sp
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from archive import AESGCM, CHUNK, Archive, digest, encode, require

BACKEND = Path(__file__).resolve().parents[2] / "backend"
COMPOSE = [
    "docker",
    "compose",
    "--project-directory",
    str(BACKEND),
    "-f",
    str(BACKEND / "compose.yaml"),
]
OBJECTS = ["python", "-c", Path(__file__).with_name("objects.py").read_text()]
SOURCE = [*COMPOSE, "exec", "-T", "db"]
S3 = [*COMPOSE, "run", "--rm", "-T", "--no-deps", "chat"]
TABLES = """accounts profiles sessions refresh_tokens auth_keys invites chats direct_chats
             memberships membership_history messages message_reactions read_receipts
             media_assets chat_events push_devices push_jobs account_presence user_blocks""".split()


def read(*cmd):
    return sp.check_output(cmd).decode().strip()


def sql(db, query):
    return read(
        *db,
        "psql",
        "-XAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "simplechat",
        "-d",
        "simplechat",
        "-c",
        query,
    )


def fingerprint(db, s3):
    tables = sql(
        db,
        " UNION ALL ".join(
            f"""SELECT '{name}',count(*),encode(sha256(convert_to(coalesce(
        string_agg(to_jsonb(t)::text,E'\\n' ORDER BY to_jsonb(t)::text),''),'UTF8')),'hex')
        FROM {name} t"""
            for name in TABLES
        ),
    )
    objects = json.loads(read(*s3, *OBJECTS, "audit"))
    for row in sql(
        db, "SELECT id,content_size,has_preview FROM media_assets WHERE status='attached'"
    ).splitlines():
        identifier, size, preview = row.split("|")
        base = f"objects/{identifier}/"
        require(objects[base + "content"][0] == int(size), "Attachment size mismatch")
        if preview == "t":
            require(objects[base + "preview"][0] > 0, "Missing preview")
    print("Verified", len(TABLES), "tables and", len(objects), "S3 objects", flush=True)
    return {"tables": sorted(tables.splitlines()), "objects": digest(encode(objects))}


def store(archive, name, cmd):
    checksums = []
    with sp.Popen(cmd, stdout=sp.PIPE) as process:
        while part := process.stdout.read(CHUNK):
            checksums.append(archive.write(f"{name}/{len(checksums)}", part))
        require(process.wait() == 0 and checksums, f"Incomplete {name}")
    return checksums


def load(archive, name, checksums, cmd):
    with sp.Popen(cmd, stdin=sp.PIPE) as process:
        with process.stdin as target:
            for index, checksum in enumerate(checksums):
                target.write(archive.read(f"{name}/{index}", checksum))
        require(process.wait() == 0, f"Could not restore {name}")


@contextmanager
def scratch():
    network = "sc-restore-" + uuid4().hex
    containers = []
    sp.check_call(["docker", "network", "create", "--internal", network], stdout=sp.DEVNULL)
    try:

        def start(alias, mount, *args):
            identifier = read(
                "docker",
                "run",
                "--rm",
                "-d",
                "--network",
                network,
                "--network-alias",
                alias,
                "--tmpfs",
                mount,
                *args,
            )
            containers.append(identifier)
            return ["docker", "exec", "-i", identifier]

        project = json.loads(read(*COMPOSE, "config", "--format", "json"))["name"]
        db = start(
            "db",
            "/var/lib/postgresql",
            "-e",
            "POSTGRES_USER=simplechat",
            "-e",
            "POSTGRES_PASSWORD=scratch-only",
            "postgres:18-alpine",
        )
        minio = start(
            "objects",
            "/data:uid=10001,gid=10001",
            "-e",
            "MINIO_ROOT_USER=restore",
            "-e",
            "MINIO_ROOT_PASSWORD=scratch-only",
            f"{project}-minio",
            "server",
            "/data",
        )
        for _ in range(60):
            if (
                sp.call(
                    [*db, "pg_isready", "-h", "127.0.0.1", "-U", "simplechat"], stdout=sp.DEVNULL
                )
                == 0
                and sp.call(
                    [*minio, "wget", "-q", "--spider", "http://127.0.0.1:9000/minio/health/ready"]
                )
                == 0
            ):
                break
            time.sleep(1)
        else:
            raise TimeoutError("Restore services not ready")
        runner = ["docker", "run", "--rm", "-i", "--network", network]
        image = f"{project}-backend:local"
        s3 = [
            *runner,
            "-e",
            "SIMPLECHAT_S3_ENDPOINT=http://objects:9000",
            "-e",
            "SIMPLECHAT_S3_ACCESS_KEY=restore",
            "-e",
            "SIMPLECHAT_S3_SECRET_KEY=scratch-only",
            image,
        ]
        upgrade = [
            *runner,
            "-e",
            "SIMPLECHAT_DATABASE_URL=postgresql+asyncpg://simplechat:scratch-only@db/simplechat",
            image,
            "alembic",
            "upgrade",
            "head",
        ]
        yield db, s3, upgrade
    finally:
        if containers:
            sp.run(["docker", "stop", *containers], stdout=sp.DEVNULL)
        sp.run(["docker", "network", "rm", network], stdout=sp.DEVNULL)


def capture(archive):
    running = read(*COMPOSE, "ps", "--status", "running", "--services").splitlines()
    require(
        not set(running).intersection(
            {
                "web",
                "api",
                "identity",
                "chat",
                "media",
                "notifications",
                "realtime",
                "worker",
                "dev",
                "migrate",
            }
        ),
        "Stop writers and the web upload proxy first",
    )
    require(
        sql(SOURCE, "SELECT count(*) FROM media_assets WHERE status='processing'") == "0",
        "Drain media processing first",
    )
    snapshot = {
        "fingerprint": fingerprint(SOURCE, S3),
        "env": archive.write("env", (BACKEND / ".env").read_bytes()),
        "postgres": store(
            archive,
            "postgres",
            [*SOURCE, "pg_dump", "-Fc", "--no-owner", "--no-acl", "-U", "simplechat", "simplechat"],
        ),
        "objects": store(archive, "objects", [*S3, *OBJECTS, "capture"]),
    }
    archive.write("manifest", encode(snapshot))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["capture", "rehearse", "compare"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--key", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    root, key = args.directory.resolve(), args.key.resolve()
    require(
        not key.is_relative_to(root)
        and all(not p.is_relative_to(BACKEND.parent) for p in (root, key)),
        "Keep the key and archive separate and outside the repository",
    )
    if args.action == "capture":
        root.mkdir(mode=0o700, parents=True)
        if not key.exists():
            key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with key.open("xb") as file:
                file.write(AESGCM.generate_key(bit_length=256))
    require(key.stat().st_mode & 0o077 == 0, "Key must be private")
    archive = Archive(root, root.parent, AESGCM(key.read_bytes()))
    if args.action == "capture":
        capture(archive)
    snapshot = json.loads(archive.read("manifest"))
    require(
        archive.read("env", snapshot["env"]) == (BACKEND / ".env").read_bytes(),
        "Local configuration changed",
    )
    if args.action == "compare":
        require(fingerprint(SOURCE, S3) == snapshot["fingerprint"], "Data changed during cutover")
    else:
        with scratch() as (db, s3, upgrade):
            load(
                archive,
                "postgres",
                snapshot["postgres"],
                [
                    *db,
                    "pg_restore",
                    "-U",
                    "simplechat",
                    "-d",
                    "simplechat",
                    "--exit-on-error",
                    "--no-owner",
                    "--no-acl",
                ],
            )
            load(archive, "objects", snapshot["objects"], [*s3, *OBJECTS, "restore"])
            require(fingerprint(db, s3) == snapshot["fingerprint"], "Restore mismatch")
            sp.check_call(upgrade)
            require(fingerprint(db, s3) == snapshot["fingerprint"], "Upgrade changed business data")
    print(f"{args.action} OK")


if __name__ == "__main__":
    main()
