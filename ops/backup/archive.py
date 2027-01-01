"""Encrypted PostgreSQL and S3 snapshots with an independent, ordered access ledger.

Use one writer per archive. Never attach a restore target to a live API.
"""

import argparse
import asyncio
import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from simplechat.bootstrap.databases import LEGACY_TABLES, TABLES, _schema, tables
from simplechat.media.infrastructure.storage import Storage
from sqlalchemy.engine import make_url

CHUNK = 4 * 1024 * 1024
RETENTION = timedelta(days=30)

# Explicit, ordered owner sets. Restore Identity and validate its access ledger
# before importing any other database, regardless of JSON key order.
LAYOUTS = {
    1: tuple(LEGACY_TABLES),
    2: (*LEGACY_TABLES, "profile"),
    3: (*LEGACY_TABLES, "profile", "inbox"),
}

# The current backup tool must also be able to take the pre-upgrade snapshot.
ADDITIONAL_TABLES = {
    "chat": {"0009_voice_transcriptions.sql": {"voice_transcriptions"}},
    "identity": {
        "0003_profile_edit.sql": {"username_claims", "username_history"},
        "0004_service_invites.sql": {"invite_policy", "invite_grants", "invite_audit"},
    },
    "notifications": {
        "0003_voip_devices.sql": {"voip_devices"},
        "0004_web_push.sql": {"web_push_state"},
        "0006_call_activities.sql": {"call_activities"},
    },
}


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def layout(owners: set[str]) -> int:
    for version, known in LAYOUTS.items():
        if owners == set(known):
            return version
    raise ValueError("Incomplete or unknown database registry")


def validate_manifest(manifest: dict[str, Any]) -> None:
    chunks = manifest["chunks"]
    if isinstance(chunks, list):
        require(
            "layout" not in manifest and isinstance(manifest["schema"], str),
            "Unexpected single-database archive",
        )
        return
    require(isinstance(chunks, dict), "Invalid service archive")
    version = layout(set(chunks))
    # The first split archives have no layout field. Match the complete,
    # independent schema inventory even for these older manifests.
    require(
        manifest.get("layout", version) == version
        and isinstance(manifest["schema"], dict)
        and manifest["schema"].keys() == chunks.keys()
        and all(isinstance(part, list) and part for part in chunks.values()),
        "Incomplete service archive",
    )


def encode(value: Any) -> bytes:
    return json.dumps(
        value, default=str, separators=(",", ":"), sort_keys=True
    ).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class Archive:
    root: Path
    ledger: Path
    cipher: AESGCM

    def __post_init__(self) -> None:
        require(
            self.root.resolve() != self.ledger.resolve(),
            "Use separate locations for archives and the access ledger",
        )

    def path(self, name: str) -> Path:
        return (self.ledger if name.startswith("access/") else self.root) / name

    def write(self, name: str, raw: bytes) -> str:
        path = self.path(name)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        nonce = os.urandom(12)
        sealed = nonce + self.cipher.encrypt(nonce, raw, name.encode())
        with path.open("xb") as file:
            file.write(sealed)
            file.flush()
            os.fsync(file.fileno())
        return digest(sealed)

    def read(self, name: str, checksum: str | None = None) -> bytes:
        sealed = self.path(name).read_bytes()
        if checksum is not None:
            require(digest(sealed) == checksum, "Archive digest mismatch")
        return self.cipher.decrypt(sealed[:12], sealed[12:], name.encode())

    def prune(self) -> int:
        # Only remove completed, authenticated snapshots inside the dedicated directory.
        removed = 0
        for manifest in self.root.glob("*/manifest"):
            if not re.fullmatch(r"[a-f0-9]{32}", manifest.parent.name):
                continue
            sid = manifest.parent.name
            data = json.loads(self.read(sid + "/manifest"))
            if datetime.fromisoformat(data["created"]) + RETENTION <= datetime.now(UTC):
                shutil.rmtree(self.path(sid))
                journal = self.path("access/" + sid)
                if journal.exists():
                    shutil.rmtree(journal)
                removed += 1
        return removed


def postgres(program: str, url: str, *args: str) -> tuple[list[str], dict[str, str]]:
    db = make_url(url)
    env = os.environ.copy()
    container = env.get("SIMPLECHAT_PG_CONTAINER")
    env.update(
        PGUSER=db.username or "postgres",
        PGDATABASE=db.database or "",
        PGPASSWORD=db.password or "",
        PGHOST="127.0.0.1" if container else db.host or "127.0.0.1",
        PGPORT="5432" if container else str(db.port or 5432),
    )
    prefix = (
        [
            "docker",
            "exec",
            "-i",
            "-e",
            "PGUSER",
            "-e",
            "PGDATABASE",
            "-e",
            "PGPASSWORD",
            "-e",
            "PGHOST",
            "-e",
            "PGPORT",
            container,
        ]
        if container
        else []
    )
    return [*prefix, program, *args], env


async def connect(url: str) -> asyncpg.Connection:
    return await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:", 1))


# Each checkpoint is a complete allow-list. A deleted/changed row cannot leak from
# the old dump, even when multiple transactions took place between checkpoints.
QUERIES = {
    "accounts": """SELECT a.id,a.security_version AS version,a.totp_step,a.is_admin,
       COALESCE((SELECT cardinality(hashes) FROM recovery_codes c WHERE c.account_id=a.id AND c.session_id IS NULL),0) AS codes
       FROM accounts a""",
    "keys": "SELECT id,counter FROM auth_keys",
    "members": "SELECT memberships.id,chat_id,account_id,role,muted,hidden,archived FROM memberships JOIN chats ON chats.id=memberships.chat_id WHERE chats.closed_at IS NULL",
    "blocks": "SELECT blocker_id,blocked_id FROM user_blocks",
    "messages": "SELECT id,content_version AS version FROM messages WHERE deleted_at IS NULL",
    "assets": "SELECT id FROM media_assets WHERE status='attached'",
}

# Seal the entire name registry independently of the dump. A cleanup between
# capture and checkpoint may discard expired rows, but never a live reservation.
# Both sides use the checkpoint cutoff and UTC for stable timestamps.
PROFILE_LEDGER = """
    SELECT jsonb_object_agg(kind, fingerprint) FROM (
        SELECT kind, encode(sha256(string_agg(h, ''::bytea ORDER BY h)), 'hex') fingerprint
        FROM (
            SELECT 'profiles' kind, sha256(convert_to(to_jsonb(p)::text, 'UTF8')) h FROM profiles p
            UNION ALL
            SELECT 'claims', sha256(convert_to(to_jsonb(c)::text, 'UTF8')) FROM username_claims c
            WHERE available_at IS NULL OR available_at > __CUTOFF__
            UNION ALL
            SELECT 'history', sha256(convert_to(to_jsonb(h)::text, 'UTF8')) FROM username_history h
            WHERE ended_at IS NULL OR ended_at + interval '2160 hours' > __CUTOFF__
        ) rows GROUP BY kind
    ) fingerprints
"""

# The quota ledger covers permanent consumption and the authority behind it.
# Outstanding reservations never survive a disaster restore. No invitation
# code, hash of a code or link needs to leave the database for this proof.
INVITE_LEDGER = """
    SELECT jsonb_build_object(
        'policy', to_jsonb(p),
        'grants', (SELECT coalesce(jsonb_agg(g ORDER BY account_id), '[]'::jsonb)
                   FROM invite_grants g),
        'redemptions', (SELECT encode(sha256(coalesce(string_agg(
            sha256(convert_to(jsonb_build_array(
                r.account_id, r.invite_id, r.redeemed_at, i.issuer_id
            )::text, 'UTF8')), ''::bytea ORDER BY r.account_id), ''::bytea)), 'hex')
            FROM invite_redemptions r JOIN invites i ON i.id=r.invite_id)
    ) FROM invite_policy p WHERE id=1
"""


def database_url(url: str, name: str) -> str:
    return make_url(url).set(database=name).render_as_string(hide_password=False)


@asynccontextmanager
async def consistent(url: str):
    """Export one read snapshot per owner behind a short, bounded write barrier."""
    async with AsyncExitStack() as snapshots:

        async def open_db(address: str) -> asyncpg.Connection:
            db = await connect(address)
            snapshots.push_async_callback(db.close)
            return db

        control = await open_db(url)
        source = await control.fetchval("SELECT current_database()")
        registry = await control.fetchval(
            "SELECT to_regclass('public.simplechat_databases') IS NOT NULL"
        )
        owners = (
            await control.fetch(
                "SELECT service,created_at FROM simplechat_databases ORDER BY service"
            )
            if registry
            else []
        )
        if not owners:
            require(
                await control.fetchval(
                    "SELECT to_regclass('public.alembic_version') IS NOT NULL"
                ),
                "Use the maintenance database, not an individual service login",
            )
            async with control.transaction(isolation="repeatable_read", readonly=True):
                version = await control.fetchval(
                    "SELECT version_num FROM alembic_version"
                )
                yield (
                    source,
                    version,
                    {
                        "legacy": (
                            control,
                            url,
                            await control.fetchval("SELECT pg_export_snapshot()"),
                        )
                    },
                )
            return

        version = layout({row["service"] for row in owners})
        source += "/" + digest(encode([dict(row) for row in owners]))
        addresses = {
            owner: database_url(url, owner + "_db") for owner in LAYOUTS[version]
        }
        readers = {
            owner: await open_db(address) for owner, address in addresses.items()
        }
        guards = {owner: await open_db(address) for owner, address in addresses.items()}
        databases = {}
        # Release SHARE as soon as every RR snapshot is pinned. Database dumps and
        # object transfer do not hold the barrier. A failed lock aborts the set.
        async with asyncio.timeout(10), AsyncExitStack() as barrier:
            for owner, guard in guards.items():
                await barrier.enter_async_context(guard.transaction())
                await guard.execute("SET LOCAL lock_timeout='3s'")
                inventory = set(tables(owner))
                await guard.execute("LOCK TABLE simplechat_schema IN SHARE MODE")
                if owner in ADDITIONAL_TABLES:
                    versions = {
                        row[0]
                        for row in await guard.fetch(
                            "SELECT version FROM simplechat_schema"
                        )
                    }
                    for revision, added in ADDITIONAL_TABLES[owner].items():
                        if revision not in versions:
                            inventory -= added
                await guard.execute(
                    "LOCK TABLE " + ", ".join(sorted(inventory)) + " IN SHARE MODE"
                )
            for owner, db in readers.items():
                await snapshots.enter_async_context(
                    db.transaction(isolation="repeatable_read", readonly=True)
                )
                databases[owner] = (
                    db,
                    addresses[owner],
                    await db.fetchval("SELECT pg_export_snapshot()"),
                )
        schema = {}
        for owner, db in readers.items():
            revisions = await db.fetch(
                "SELECT service,version,sha256 FROM simplechat_schema ORDER BY version"
            )
            require(
                revisions and all(r["service"] == owner for r in revisions),
                "Invalid migration history",
            )
            schema[owner] = [dict(r) for r in revisions]
        yield source, schema, databases


def owner_connection(databases, owner):
    return databases["legacy" if "legacy" in databases else owner][0]


async def checkpoint(archive: Archive, url: str, sid: str) -> str:
    manifest = json.loads(archive.read(sid + "/manifest"))
    validate_manifest(manifest)
    async with consistent(url) as (source, schema, databases):
        require(source == manifest["source"], "Wrong source database")
        require(schema == manifest["schema"], "Incompatible schema")
        state = {}
        for name, query in QUERIES.items():
            db = owner_connection(
                databases, "identity" if name in {"accounts", "keys"} else "chat"
            )
            state[name] = [dict(row) for row in await db.fetch(query)]
        at = await owner_connection(databases, "chat").fetchval(
            "SELECT transaction_timestamp()"
        )
        identity = owner_connection(databases, "identity")
        await identity.execute("SET LOCAL TIME ZONE 'UTC'")
        if await identity.fetchval(
            "SELECT to_regclass('public.username_claims') IS NOT NULL"
        ):
            await identity.execute("SELECT sc_verify_usernames()")
            state["profile_cutoff"] = at.isoformat()
            state["profile_ledger"] = json.loads(
                await identity.fetchval(
                    PROFILE_LEDGER.replace("__CUTOFF__", "$1::timestamptz"), at
                )
                or "{}"
            )
        if await identity.fetchval(
            "SELECT to_regclass('public.invite_policy') IS NOT NULL"
        ):
            await identity.execute("SELECT sc_verify_invites()")
            ledger = await identity.fetchval(INVITE_LEDGER)
            require(ledger is not None, "Missing or inconsistent invitation policy")
            state["invite_ledger"] = json.loads(ledger)
    records = sorted(archive.path("access/" + sid).glob("*.sealed"))
    previous = digest(records[-1].read_bytes()) if records else manifest["snapshot"]
    number = len(records) + 1
    entry = {"previous": previous, "at": at.isoformat(), "state": state}
    value = archive.write(
        f"access/{sid}/{number:08}.sealed",
        gzip.compress(encode(entry), compresslevel=3),
    )
    return f"{number}-{value}"


def latest(
    archive: Archive, sid: str, receipt: str, manifest: dict[str, Any]
) -> dict[str, Any]:
    number, checksum = receipt.split("-", 1)
    records = sorted(archive.path("access/" + sid).glob("*.sealed"))
    require(
        len(records) == int(number) > 0,
        "Access ledger is incomplete or receipt is stale",
    )
    previous = manifest["snapshot"]
    at = datetime.fromisoformat(manifest["created"])
    state: dict[str, Any] = {}
    for index, path in enumerate(records, 1):
        name = f"access/{sid}/{index:08}.sealed"
        require(path == archive.path(name), "Missing access checkpoint")
        value = digest(path.read_bytes())
        entry = json.loads(gzip.decompress(archive.read(name, value)))
        require(
            entry["previous"] == previous and datetime.fromisoformat(entry["at"]) >= at,
            "Invalid checkpoint order",
        )
        previous = value
        at = datetime.fromisoformat(entry["at"])
        state = entry["state"]
    require(checksum == previous, "Unverified access checkpoint")
    return state


def dump(archive: Archive, sid: str, url: str, snapshot: str) -> list[str]:
    cmd, env = postgres(
        "pg_dump",
        url,
        "--no-owner",
        "--no-acl",
        "--exclude-table-data=public.presence_connections",
        "--snapshot=" + snapshot,
        "--format=plain",
    )
    chunks = []
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, env=env) as process:
        assert process.stdout
        try:
            while data := process.stdout.read(CHUNK):
                chunks.append(archive.write(f"{sid}/db/{len(chunks)}", data))
        except BaseException:
            process.kill()
            raise
        require(process.wait() == 0 and bool(chunks), "PostgreSQL backup failed")
    return chunks


async def capture(archive: Archive, url: str, objects: Storage) -> str:
    sid = uuid4().hex
    async with consistent(url) as (database, schema, databases):
        db = owner_connection(databases, "chat")
        at = await db.fetchval("SELECT transaction_timestamp()")
        rows = await db.fetch(
            "SELECT id,content_type,content_size,has_preview FROM media_assets WHERE status='attached'"
        )
        parts = {}
        for owner, (_, address, snap) in databases.items():
            prefix = sid if owner == "legacy" else sid + "/" + owner
            parts[owner] = await asyncio.to_thread(dump, archive, prefix, address, snap)
        chunks = parts.get("legacy", parts)
    files = []
    for row in rows:
        for variant in ["content", "preview"] if row["has_preview"] else ["content"]:
            name = f"objects/{row['id']}/{variant}"
            data = await asyncio.to_thread(objects.get, name, 104857600)
            if variant == "content":
                require(len(data) == row["content_size"], "Attachment size mismatch")
            checksum = archive.write(sid + "/" + name, data)
            files.append(
                {
                    "name": name,
                    "type": row["content_type"]
                    if variant == "content"
                    else "image/jpeg",
                    "sealed": checksum,
                    "sha256": digest(data),
                }
            )
    manifest = {
        "schema": schema,
        "source": database,
        "bucket": objects.bucket,
        "created": at.isoformat(),
        "chunks": chunks,
        "files": files,
        "snapshot": digest(encode([chunks, files])),
    }
    if isinstance(chunks, dict):
        manifest["layout"] = layout(set(chunks))
    archive.write(sid + "/manifest", encode(manifest))
    return sid


def reconciliation(owner: str) -> bytes:
    # Never authorize a response from the pre-reconciliation projection.
    if owner == "profile":
        return b"TRUNCATE public.public_profiles;"
    if owner == "inbox":
        return b"TRUNCATE public.inbox_counts;"
    sql = Path(__file__).with_name("reconcile.sql").read_text()
    sql = sql.replace(
        "__PROFILE_LEDGER__", PROFILE_LEDGER.replace("__CUTOFF__", "cutoff")
    )
    sql = sql.replace("__INVITE_LEDGER__", INVITE_LEDGER)
    if owner == "legacy":
        return sql.replace("__ACCOUNT_TABLE__", "accounts").encode()
    require(owner in TABLES, "Unknown database owner")
    sql = sql.replace("__ACCOUNT_TABLE__", "current_accounts")
    chunks = []
    enabled = False
    for line in sql.splitlines():
        if line.startswith("-- @"):
            enabled = owner in line[4:].split()
        elif enabled:
            chunks.append(line)
    return "\n".join(chunks).encode()


def import_sql(
    archive: Archive,
    url: str,
    sid: str,
    chunks: list[str],
    state: dict[str, Any],
    owner: str = "legacy",
) -> None:
    # Let psql commit schema, rows, revocations and purge as one transaction.
    # An interrupted stream closes the session without the final COMMIT.
    cmd, env = postgres("psql", url, "-X", "--quiet", "--set=ON_ERROR_STOP=1")
    sql = reconciliation(owner)
    access = base64.b64encode(encode(state))
    with subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as p:
        assert p.stdin
        try:
            p.stdin.write(b"""BEGIN;
DO $guard$
BEGIN
    IF current_database() !~ '^simplechat_restore_[a-zA-Z0-9_]+$'
       OR EXISTS (SELECT 1 FROM pg_tables WHERE schemaname='public')
    THEN RAISE EXCEPTION 'Restore requires an isolated, empty database'; END IF;
END
$guard$;
""")
            for index, check in enumerate(chunks):
                p.stdin.write(archive.read(f"{sid}/db/{index}", check))
            p.stdin.write(b"\n" + sql.replace(b"__ACCESS__", access) + b"\nCOMMIT;\n")
            p.stdin.close()
        except BaseException:
            p.kill()
            raise
        require(
            p.wait() == 0,
            f"Database restore rejected for {owner}. Check permissions and access checkpoint, including credential, profile and invitation changes.",
        )


async def rebuild_profiles(connections: dict[str, asyncpg.Connection]) -> None:
    # No live service or broker is needed to restore a consistent directory.
    # Upgrade split archives predating the registry before copying any rows.
    async with AsyncExitStack() as stack:
        for owner in ("identity", "chat", "profile"):
            db = connections[owner]
            await stack.enter_async_context(db.transaction())
            await _schema(db, owner, True)
        identity = connections["identity"]
        await identity.execute("SELECT sc_verify_usernames()")
        chat, profile = connections["chat"], connections["profile"]
        await chat.execute("TRUNCATE chat_profiles")
        await profile.execute("TRUNCATE public_profiles")
        columns = ("account_id", "username", "display_name", "profile_version")
        profiles = await identity.cursor(
            "SELECT account_id,username,display_name,profile_version,now() FROM profiles"
        )
        while rows := await profiles.fetch(1000):
            await chat.copy_records_to_table(
                "chat_profiles", records=rows, columns=(*columns, "updated_at")
            )
            await profile.copy_records_to_table(
                "public_profiles", records=(row[:4] for row in rows), columns=columns
            )


async def restore(
    archive: Archive, url: str, objects: Storage, sid: str, receipt: str
) -> dict[str, Any]:
    require(re.fullmatch(r"[0-9a-f]{32}", sid) is not None, "Invalid snapshot id")
    manifest = json.loads(archive.read(sid + "/manifest"))
    validate_manifest(manifest)
    require(
        datetime.fromisoformat(manifest["created"]) + RETENTION > datetime.now(UTC),
        "Snapshot expired",
    )
    target = make_url(url).database or ""
    require(
        target.startswith("simplechat_restore_") and target != manifest["source"],
        "Specify an isolated restore database",
    )
    require(
        objects.bucket.startswith("simplechat-restore-")
        and objects.bucket != manifest["bucket"],
        "Specify an isolated restore bucket",
    )
    state = latest(archive, sid, receipt, manifest)
    split = isinstance(manifest["chunks"], dict)
    require(
        re.fullmatch("simplechat_restore_[a-zA-Z0-9_]+", target) is not None,
        "Invalid target name",
    )
    targets = {"legacy": url}
    if split:
        targets = {owner: database_url(url, target + "_" + owner) for owner in TABLES}
    require(
        all(len(make_url(address).database) <= 63 for address in targets.values()),
        "Restore name too long",
    )
    async with AsyncExitStack() as stack:
        connections = {}
        for owner, address in targets.items():
            connection = await connect(address)
            stack.push_async_callback(connection.close)
            connections[owner] = connection
            require(
                not await connection.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_tables WHERE schemaname='public')"
                ),
                "Target database must be empty",
            )
        client = objects._objects
        try:
            client.head_bucket(Bucket=objects.bucket)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
        else:
            raise ValueError("Restore requires a new private bucket")
        client.create_bucket(Bucket=objects.bucket)
        require(
            not client.list_objects_v2(Bucket=objects.bucket, MaxKeys=1).get(
                "KeyCount"
            ),
            "Target bucket must be empty",
        )
        for owner, address in targets.items():
            if split and owner not in manifest["chunks"]:
                # Only a missing derived database is allowed by validate_manifest.
                async with connections[owner].transaction():
                    await _schema(connections[owner], owner, False)
                continue
            prefix = sid + "/" + owner if split else sid
            chunks = manifest["chunks"][owner] if split else manifest["chunks"]
            await asyncio.to_thread(
                import_sql, archive, address, prefix, chunks, state, owner
            )
        if split:
            await rebuild_profiles(connections)
        connection = connections["chat" if split else "legacy"]
        attached = {
            str(row["id"]): row["has_preview"]
            for row in await connection.fetch(
                "SELECT id,has_preview FROM media_assets WHERE status='attached'"
            )
        }
        expected = {
            f"objects/{key}/{v}"
            for key, preview in attached.items()
            for v in (("content", "preview") if preview else ("content",))
        }
        count = 0
        for item in manifest["files"]:
            name = item["name"]
            if name not in expected:
                continue
            data = archive.read(sid + "/" + name, item["sealed"])
            await asyncio.to_thread(objects.put, name, data, item["type"])
            require(
                digest(await asyncio.to_thread(objects.get, name, len(data)))
                == item["sha256"],
                "Object readback failed",
            )
            expected.remove(name)
            count += 1
        require(not expected, "Missing archived objects")
        return {
            "objects": count,
            "assets": len(attached),
            "snapshot_at": manifest["created"],
            "messages": await connection.fetchval(
                "SELECT count(*) FROM messages WHERE deleted_at IS NULL"
            ),
        }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["capture", "checkpoint", "restore", "prune"]
    )
    parser.add_argument("--snapshot", type=UUID)
    parser.add_argument("--receipt")
    args = parser.parse_args()
    os.umask(0o077)
    archive = Archive(
        Path(os.environ["SIMPLECHAT_BACKUP_DIR"]),
        Path(os.environ["SIMPLECHAT_LEDGER_DIR"]),
        AESGCM(bytes.fromhex(os.environ["SIMPLECHAT_BACKUP_KEY"])),
    )
    if args.command == "prune":
        print(json.dumps({"expired": archive.prune()}))
        return
    url = os.environ["SIMPLECHAT_DATABASE_URL"]
    if args.command == "checkpoint":
        require(bool(args.snapshot), "Snapshot required")
        print(await checkpoint(archive, url, args.snapshot.hex))
        return
    objects = Storage.from_env()
    require(objects is not None, "Set the S3 parameters")
    assert objects
    if args.command == "capture":
        sid = await capture(archive, url, objects)
        print(
            json.dumps(
                {"snapshot": sid, "receipt": await checkpoint(archive, url, sid)}
            )
        )
    else:
        require(
            bool(args.snapshot and args.receipt), "Snapshot and latest receipt required"
        )
        print(
            json.dumps(
                await restore(archive, url, objects, args.snapshot.hex, args.receipt)
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
