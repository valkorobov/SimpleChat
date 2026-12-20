"""Loopback-only test server, disposable database and synthetic identities."""

import asyncio
import hashlib
import ipaddress
import os
import secrets
import socket
import ssl
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import asyncpg
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy.engine import URL

LOOPBACK = "127.0.0.1"
BACKEND = Path(os.getenv("LOAD_BACKEND", Path(__file__).resolve().parents[2] / "backend"))


def certificate(directory):
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, LOOPBACK)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=2))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(LOOPBACK))]),
            critical=False,
        )
        .sign(private, hashes.SHA256())
    )
    keypath = Path(directory) / "key.pem"
    certpath = Path(directory) / "cert.pem"
    keypath.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    certpath.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return keypath, certpath


@asynccontextmanager
async def environment():
    # Never select an existing application database or an external endpoint.
    pg = dict(
        host=LOOPBACK,
        port=int(os.environ["PGPORT"]),
        user=os.environ["PGUSER"],
        password=os.environ.get("PGPASSWORD"),
    )
    name = "simplechat_load_" + secrets.token_hex(8)
    admin = await asyncpg.connect(**pg, database="postgres")
    try:
        await admin.execute(f"CREATE DATABASE {name} TEMPLATE template0")
    except BaseException:
        await admin.close()
        raise
    try:
        url = URL.create(
            "postgresql+asyncpg",
            database=name,
            username=pg["user"],
            password=pg["password"],
            host=LOOPBACK,
            port=pg["port"],
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("SIMPLECHAT_")}
        env.update(
            PYTHONPATH=str(BACKEND / "src"),
            SIMPLECHAT_REFRESH_KEY=secrets.token_hex(32),
            SIMPLECHAT_DATABASE_URL=url.render_as_string(hide_password=False),
        )

        async def launch(*args):
            return await asyncio.create_subprocess_exec(
                sys.executable, "-m", *args, cwd=BACKEND, env=env
            )

        if await (await launch("alembic", "upgrade", "head")).wait():
            raise RuntimeError("migrations failed")
        db = await asyncpg.connect(**pg, database=name)
        try:
            fixture = await seed(db)
            with TemporaryDirectory() as directory:
                key, cert = certificate(directory)
                tls = ssl.create_default_context(cafile=str(cert))
                with socket.socket() as sock:
                    sock.bind((LOOPBACK, 0))
                    port = sock.getsockname()[1]
                server = await launch(
                    "uvicorn",
                    "simplechat.main:create_app",
                    "--factory",
                    "--host",
                    LOOPBACK,
                    "--port",
                    str(port),
                    "--no-access-log",
                    "--log-level",
                    "warning",
                    "--ssl-keyfile",
                    str(key),
                    "--ssl-certfile",
                    str(cert),
                    "--timeout-graceful-shutdown",
                    "4",
                )
                try:
                    yield db, fixture, tls, f"{LOOPBACK}:{port}", server
                finally:
                    if server.returncode is None:
                        server.terminate()
                    await server.wait()
        finally:
            await db.close()
    finally:
        try:
            await admin.execute(f"DROP DATABASE {name}")
        finally:
            await admin.close()


async def seed(db):
    accounts = [uuid4() for _ in range(1000)]
    sessions = [uuid4() for _ in range(300)]
    tokens = [secrets.token_urlsafe(32) for _ in sessions]
    headers = [
        {
            "X-SimpleChat-Client": "ios",
            "Authorization": "Bearer " + token,
            "X-Session-Id": str(session),
        }
        for session, token in zip(sessions, tokens, strict=True)
    ]
    chats = [uuid4() for _ in range(250)]
    # Group, 50 active private conversations, then another 199 for account 200.
    participants = [list(range(200))] + [[i, i + 1] for i in range(200, 300, 2)]
    participants.extend([200, i] for i in range(300, 499))
    members = {(i, user): uuid4() for i, people in enumerate(participants) for user in people}
    async with db.transaction():
        await db.executemany(
            """INSERT INTO accounts(id,login,created_at) VALUES($1,$2,now())""",
            [(uid, f"load{i:04}") for i, uid in enumerate(accounts)],
        )
        await db.execute(
            "INSERT INTO profiles(account_id,username,display_name) SELECT id,login,login FROM accounts"
        )
        await db.executemany(
            """
          INSERT INTO sessions(id,account_id,client,device_name,created_at,last_user_activity_at,
            generation,access_hash,access_expires_at)
          VALUES($1,$2,'ios','Load',now(),now(),1,$3,now()+interval '30 minutes')
        """,
            [
                (sid, accounts[i], hashlib.sha256(tokens[i].encode()).digest())
                for i, sid in enumerate(sessions)
            ],
        )
        await db.executemany(
            """
          INSERT INTO chats(id,kind,title,created_at,last_event_seq) VALUES($1,$2,$3,now(),$4)
        """,
            [
                (
                    chat,
                    "direct" if i else "group",
                    None if i else "Load",
                    100000 if not i else int(i > 50),
                )
                for i, chat in enumerate(chats)
            ],
        )
        await db.executemany(
            """
          INSERT INTO direct_chats(chat_id,first_account_id,second_account_id) VALUES($1,$2,$3)
        """,
            [
                (chats[i], *sorted(accounts[p] for p in participants[i]))
                for i in range(1, len(chats))
            ],
        )
        await db.executemany(
            """
          INSERT INTO memberships(id,chat_id,account_id,role,opened_at) VALUES($1,$2,$3,$4,now())
        """,
            [
                (mid, chats[i], accounts[p], "owner" if (i, p) == (0, 0) else "member")
                for (i, p), mid in members.items()
            ],
        )
        await db.execute(
            """
          INSERT INTO messages(id,chat_id,sender_id,client_message_id,submission_digest,kind,text,
                               created_seq,updated_seq,content_version,created_at)
          SELECT gen_random_uuid(),id,CASE WHEN kind='group' THEN $1::uuid ELSE $2::uuid END,
                 gen_random_uuid(),sha256(convert_to('fixture '||seq,'UTF8')),'text',
                 'Synthetic history '||seq,seq,seq,1,now()-(last_event_seq-seq)*interval '1 second'
          FROM chats CROSS JOIN LATERAL generate_series(1,last_event_seq) seq
        """,
            accounts[0],
            accounts[200],
        )
        await db.execute("""
          INSERT INTO chat_events(chat_id,seq,kind,entity_id,created_at)
          SELECT chat_id,created_seq,'message.created',id,created_at FROM messages
        """)
    await db.execute("ANALYZE")
    return headers, [str(chat) for chat in chats], participants, members
