"""Cold, local Compose cutover for a small installation. Never restore over a live target."""

import argparse
import json
import os
import subprocess as sp
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from archive import AESGCM, CHUNK, LAYOUTS, Archive, digest, encode, layout, require
from simplechat.bootstrap.databases import fingerprint_row_sql, tables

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
# The offline copy requires full access, including pending uploads. Chat only
# has a staging credential and File Delivery can only read prepared objects.
S3 = [
    *COMPOSE,
    "-f",
    str(BACKEND.parent / "ops/file-delivery-probe.compose.yaml"),
    "run",
    "--rm",
    "-T",
    "--no-deps",
    "media-probe",
]
TABLES = [
    "accounts",
    "profiles",
    "sessions",
    "refresh_tokens",
    "auth_keys",
    "invites",
    "chats",
    "direct_chats",
    "memberships",
    "membership_history",
    "messages",
    "message_reactions",
    "read_receipts",
    "media_assets",
    "chat_events",
    "push_devices",
    "push_jobs",
    "account_presence",
    "user_blocks",
]


def read(*cmd):
    return sp.check_output(cmd).decode().strip()


def sql(db, query, database="simplechat"):
    return read(
        *db,
        "psql",
        "-XAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "simplechat",
        "-d",
        database,
        "-c",
        query,
    )


def registered_owners(db):
    if sql(db, "SELECT to_regclass('public.simplechat_databases') IS NOT NULL") != "t":
        return ()
    registered = set(sql(db, "SELECT service FROM simplechat_databases").splitlines())
    return LAYOUTS[layout(registered)] if registered else ()


def table_fingerprints(db, owners, *, split, complete=True):
    checks = []
    for owner in owners:
        database = owner + "_db" if split else "simplechat"
        queries = []
        for name in tables(owner):
            # Migrations discard ASR leases and cached results on restore.
            # This table may also be absent on the pre-upgrade database.
            if name == "voice_transcriptions":
                continue
            row = fingerprint_row_sql(name)
            if complete:
                # Adding a new empty table must preserve older archive fingerprints.
                optional = name in {
                    "voip_devices",
                    "web_push_state",
                    "call_activities",
                    "username_claims",
                    "username_history",
                    "invite_policy",
                    "invite_grants",
                    "invite_audit",
                }
                if optional and (
                    not split
                    or sql(
                        db, f"SELECT to_regclass('public.{name}') IS NOT NULL", database
                    )
                    != "t"
                ):
                    continue
                predicate = (
                    f" WHERE owner='sc_{owner}'" if name.startswith("service_") else ""
                )
                if name == "invite_policy":
                    # Ignore only the singleton seeded by the migration. A missing
                    # policy must not compare equal to the original enabled state.
                    require(
                        sql(
                            db,
                            "SELECT count(*) FROM invite_policy WHERE id=1",
                            database,
                        )
                        == "1",
                        "Missing invitation policy",
                    )
                    predicate = " WHERE NOT (id=1 AND issuance_enabled AND version=1)"
                # The initial active claim and open period can be derived
                # exactly from a pre-registry dump. Include every later change.
                if name in {"username_claims", "username_history"}:
                    suffix = (
                        "t.available_at IS NULL"
                        if name == "username_claims"
                        else ("t.ended_at IS NULL AND t.started_at=a.created_at")
                    )
                    predicate = f""" WHERE NOT EXISTS (
                        SELECT FROM profiles p JOIN accounts a ON a.id=p.account_id
                        WHERE p.account_id=t.account_id AND p.username=t.username
                        AND p.username_changed_at IS NULL AND {suffix})"""
                having = " HAVING count(*) > 0" if optional else ""
                queries.append(f"""
                    SELECT '{owner}/{name}',count(*),encode(sha256(coalesce(
                        string_agg(h,''::bytea ORDER BY h),''::bytea)),'hex')
                    FROM (SELECT sha256(convert_to({row}::text,'UTF8')) h FROM {name} t{predicate}) s{having}
                """)
            elif name in TABLES:
                # Match archives made before service migrations were introduced.
                queries.append(f"""SELECT '{name}',count(*),encode(sha256(convert_to(coalesce(
                string_agg({row}::text,E'\\n' ORDER BY {row}::text),''),'UTF8')),'hex')
                FROM {name} t""")
        if queries:
            checks.extend(sql(db, " UNION ALL ".join(queries), database).splitlines())
    return sorted(checks)


def fingerprint(db, s3, owners, *, split=None, complete=True):
    if split is None:
        split = bool(registered_owners(db))
    checks = table_fingerprints(db, owners, split=split, complete=complete)
    objects = json.loads(read(*s3, *OBJECTS, "audit"))
    for row in sql(
        db,
        "SELECT id,content_size,has_preview FROM media_assets WHERE status='attached'",
        "chat_db" if split else "simplechat",
    ).splitlines():
        identifier, size, preview = row.split("|")
        base = f"objects/{identifier}/"
        require(objects[base + "content"][0] == int(size), "Attachment size mismatch")
        if preview == "t":
            require(objects[base + "preview"][0] > 0, "Missing preview")
    print("Verified", len(checks), "tables and", len(objects), "S3 objects", flush=True)
    return {"tables": checks, "objects": digest(encode(objects))}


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
    sp.check_call(
        ["docker", "network", "create", "--internal", network], stdout=sp.DEVNULL
    )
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
                    [*db, "pg_isready", "-h", "127.0.0.1", "-U", "simplechat"],
                    stdout=sp.DEVNULL,
                )
                == 0
                and sp.call(
                    [
                        *minio,
                        "wget",
                        "-q",
                        "--spider",
                        "http://127.0.0.1:9000/minio/health/ready",
                    ]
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
            "python",
            "-c",
            """
import asyncio, os, secrets, subprocess, sys
from simplechat.bootstrap.databases import TABLES, migrate
for service in TABLES:
    os.environ['SIMPLECHAT_' + service.upper() + '_PASSWORD'] = secrets.token_hex(32)
os.environ['SIMPLECHAT_CHAT_READ_PASSWORD'] = secrets.token_hex(32)
os.environ['SIMPLECHAT_CHAT_WRITE_PASSWORD'] = secrets.token_hex(32)
os.environ['SIMPLECHAT_SESSION_PASSWORD'] = secrets.token_hex(32)
restore = sys.argv[1] == 'restore'
if not restore:
    subprocess.check_call(['alembic', 'upgrade', 'head'])
asyncio.run(migrate(restore=restore, split=not restore))
asyncio.run(migrate())
""",
        ]
        yield db, s3, upgrade
    finally:
        if containers:
            sp.run(["docker", "stop", *containers], stdout=sp.DEVNULL, check=False)
        sp.run(["docker", "network", "rm", network], stdout=sp.DEVNULL, check=False)


def capture(archive):
    running = read(
        *COMPOSE,
        "--profile",
        "chat-read",
        "--profile",
        "transcription",
        "ps",
        "--status",
        "running",
        "--services",
    ).splitlines()
    require(
        not set(running).intersection(
            {
                "web",
                "api",
                "identity",
                "session",
                "chat",
                "chat-read",
                "chat-write",
                "transcription",
                "media",
                "notifications",
                "realtime",
                "calls",
                "presence",
                "file-delivery",
                "profile",
                "inbox",
                "worker",
                "dev",
                "migrate",
            }
        ),
        "Stop writers and the web upload proxy first",
    )
    owners = registered_owners(SOURCE)
    split = bool(owners)
    if not split:
        require(
            sql(SOURCE, "SELECT version_num FROM alembic_version") == "0018",
            "Upgrade to the final shared schema before capture",
        )
    require(
        sql(
            SOURCE,
            "SELECT count(*) FROM media_assets WHERE status='processing'",
            "chat_db" if split else "simplechat",
        )
        == "0",
        "Drain media processing first",
    )
    databases = [name + "_db" for name in owners] if split else ["simplechat"]
    snapshot = {
        "version": 2,
        "layout": layout(set(owners)) if split else 0,
        "fingerprint": fingerprint(SOURCE, S3, owners or LAYOUTS[1], split=split),
        "env": archive.write("env", (BACKEND / ".env").read_bytes()),
        "postgres": {
            database: store(
                archive,
                database,
                [
                    *SOURCE,
                    "pg_dump",
                    "-Fc",
                    "--no-owner",
                    "--no-acl",
                    "-U",
                    "simplechat",
                    database,
                ],
            )
            for database in databases
        },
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
    saved = archive.read("env", snapshot["env"])
    if args.action != "rehearse":
        require(saved == (BACKEND / ".env").read_bytes(), "Local configuration changed")
    complete = snapshot.get("version") == 2
    dumps = snapshot["postgres"] if complete else {"simplechat": snapshot["postgres"]}
    split = "simplechat" not in dumps
    version = layout({name.removesuffix("_db") for name in dumps}) if split else 0
    owners = LAYOUTS[version or 1]
    require(
        snapshot.get("layout", version) == version
        and set(dumps)
        == ({owner + "_db" for owner in owners} if split else {"simplechat"}),
        "Incomplete database archive",
    )
    if args.action == "compare":
        require(
            fingerprint(SOURCE, S3, owners, complete=complete)
            == snapshot["fingerprint"],
            "Data changed during cutover",
        )
    else:
        with scratch() as (db, s3, upgrade):
            for database, checksums in dumps.items():
                if split:
                    sp.check_call(
                        [
                            *db,
                            "createdb",
                            "-U",
                            "simplechat",
                            "-T",
                            "template0",
                            database,
                        ]
                    )
                load(
                    archive,
                    database if complete else "postgres",
                    checksums,
                    [
                        *db,
                        "pg_restore",
                        "-U",
                        "simplechat",
                        "-d",
                        database,
                        "--exit-on-error",
                        "--no-owner",
                        "--no-acl",
                    ],
                )
            load(archive, "objects", snapshot["objects"], [*s3, *OBJECTS, "restore"])
            require(
                fingerprint(db, s3, owners, split=split, complete=complete)
                == snapshot["fingerprint"],
                "Restore mismatch",
            )
            sp.check_call([*upgrade, "restore" if split else "split"])
            require(
                sql(db, "SELECT count(*) FROM voice_transcriptions", "chat_db") == "0",
                "Restored voice transcription queue is not empty",
            )
            require(
                fingerprint(db, s3, owners, complete=complete)
                == snapshot["fingerprint"],
                "Upgrade changed business data",
            )
    print(f"{args.action} OK")


if __name__ == "__main__":
    main()
