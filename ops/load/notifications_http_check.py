"""Exercise Notifications through Caddy in the disposable provider-free fixture."""

import base64
import hashlib
import re
import secrets
from uuid import UUID, uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from failures import require


async def verify_callback(stack):
    # Notifications has BusyBox only. Write headers through the shell builtin so
    # neither credential is exposed in process arguments or in the test output.
    callback = r"""
check() {
    status=$(
        printf 'POST /internal/calls/web-push-claim HTTP/1.1\r\nHost: calls:8000\r\nX-Internal-Token: %s\r\nContent-Length: 0\r\nConnection: close\r\n\r\n' "$1" |
            nc -w 5 calls 8000 | awk 'NR == 1 {print $2}'
    )
    if [ "$status" != "$2" ]; then
        echo "Notifications callback expected $2, got $status" >&2
        exit 1
    fi
}
check "$SIMPLECHAT_VOIP_RPC_KEY" 403
check "$SIMPLECHAT_WEB_CALL_RPC_KEY" 422
"""
    await stack.compose("exec", "-T", "notifications", "sh", "-eu", "-c", callback)


async def request(api, method, route, actor, status, code=None, body=None):
    response = await api.request(method, "/v1/notifications/" + route, headers=actor, json=body)
    label = f"{method} {route.split('/')[0]}"
    require(
        response.status_code == status, f"{label} got {response.status_code}, expected {status}"
    )
    require(
        set(response.headers.get_list("cache-control")) == {"no-store"}
        and set(response.headers.get_list("x-content-type-options")) == {"nosniff"},
        f"{label} lost privacy headers",
    )
    if status == 204:
        require(not response.content, f"{label} returned a body")
        return
    require(response.headers.get("content-type") == "application/json", f"{label} is not JSON")
    result = response.json()
    if status >= 400:
        require(result == {"code": code}, f"{label} unexpected error payload")
    return result


async def web_check(api, db, web, account, first, point):
    sid = UUID(web["X-Session-Id"])
    revision = await db.fetchval("SELECT revision FROM web_push_state WHERE session_id=$1", sid)
    require((revision is None) == first, "Web opt-out revision lost on restart")
    status = {
        "available": False,
        "revision": revision or "initial",
        "vapid": None,
        "binding": None,
        "supports_events": True,
        "incoming_call_available": False,
    }
    require(await request(api, "GET", "web", web, 200) == status, "Unexpected Web Push status")
    await request(api, "GET", "web", web | {"Cookie": ""}, 401, "invalid_session")
    await request(
        api, "GET", "web", web | {"Origin": "https://invalid.test"}, 403, "invalid_origin"
    )
    await request(api, "DELETE", "web", web, 422, "invalid_request")

    # Model a previously subscribed browser while Web Push is paused. Reading
    # status must expose only public fields and DELETE must remain available.
    if revision is None:
        revision = str(uuid4())
        await db.execute(
            "INSERT INTO web_push_state(session_id,revision) VALUES ($1,$2)", sid, revision
        )
    device = uuid4()
    await db.execute(
        """INSERT INTO push_devices(id,account_id,session_id,digest,ciphertext,channel,
                   web_mode,web_key_id,web_message_since,web_call_since)
           VALUES ($1,$2,$3,$4,$5,'web','full','fixture',now(),now())""",
        device,
        account,
        sid,
        secrets.token_bytes(32),
        secrets.token_bytes(64),
    )
    events = {"message": True, "membership": False, "security": False, "incoming_call": True}
    binding = {"binding_id": str(device), "key_id": "fixture", "mode": "full", "events": events}
    current = web | {"X-Binding-Revision": revision}
    await request(api, "DELETE", "web", current | {"X-CSRF-Protection": "0"}, 403, "invalid_csrf")
    stale = web | {"X-Binding-Revision": "stale"}
    await request(api, "DELETE", "web", stale, 409, "binding_conflict")
    body = {
        "key_id": "fixture",
        "mode": "full",
        "events": events,
        "subscription": {
            "endpoint": "https://fcm.googleapis.com/" + uuid4().hex,
            "keys": {
                "auth": secrets.token_urlsafe(16),
                "p256dh": base64.urlsafe_b64encode(point).decode().rstrip("="),
            },
        },
    }
    await request(api, "PUT", "web", current, 422, "invalid_request", body | {"events": None})
    await request(api, "PUT", "web", current, 503, "push_unavailable", body)
    require(
        await request(api, "GET", "web", web, 200)
        == status | {"revision": revision, "binding": binding},
        "Failed Web Push mutation altered the subscription",
    )
    await request(api, "DELETE", "web", current, 204)
    after = await db.fetchval("SELECT revision FROM web_push_state WHERE session_id=$1", sid)
    require(after and after != revision, "Web Push removal did not advance revision")
    await request(api, "DELETE", "web", current, 204)
    require(
        await request(api, "GET", "web", web, 200) == status | {"revision": after},
        "Web Push removal was not idempotent",
    )


async def device_check(api, db, ios, web, account, point):
    sid = UUID(ios["X-Session-Id"])
    token = secrets.token_hex(32)
    preview = {"version": 1, "mode": "full", "public_key": base64.b64encode(point).decode()}
    body = {"token": token, "preview": preview}
    await request(api, "GET", "web", ios, 403, "forbidden")
    await request(api, "PUT", "device", web, 403, "forbidden", body)
    await request(api, "PUT", "device", ios, 422, "invalid_request", {"token": "00"})
    await request(api, "PUT", "device", ios, 503, "push_unavailable", body)
    device = uuid4()
    await db.execute(
        """INSERT INTO push_devices(id,account_id,session_id,digest,ciphertext)
           VALUES($1,$2,$3,$4,$5)""",
        device,
        account,
        sid,
        secrets.token_bytes(32),
        secrets.token_bytes(64),
    )
    # An unregistered device must not retain a queued job, even while APNs is off.
    await db.execute("INSERT INTO push_jobs(device_id,event_id) VALUES ($1,1)", device)
    invalid = ios | {"Authorization": "Bearer " + secrets.token_urlsafe(32)}
    await request(api, "DELETE", "device", invalid, 401, "invalid_session")
    require(await db.fetchval("SELECT 1 FROM push_jobs WHERE device_id=$1", device), "Lost iOS job")
    await request(api, "DELETE", "device", ios, 204)
    require(
        not await db.fetchval("SELECT 1 FROM push_devices WHERE session_id=$1", sid)
        and not await db.fetchval("SELECT 1 FROM push_jobs WHERE device_id=$1", device),
        "Deleting iOS binding retained a device or job",
    )


# Run from the actual Calls container. No RPC credentials leave the project.
CALLS_RPC = """
import hashlib, os, sys
from uuid import UUID, uuid4
import httpx

sid, account = sys.argv[1:]
secret = hashlib.sha256(b"fixture:" + UUID(sid).bytes).hexdigest()
voip = {"session_id": sid, "device_secret": secret}
group = {"room_id": str(uuid4()), "account_id": account, "sender": str(uuid4()),
         "job_id": str(uuid4()), "membership_id": None}
with httpx.Client(base_url="http://notifications:8000", trust_env=False) as api:
    def check(route, key, body, status):
        auth = {"X-Internal-Token": os.environ["SIMPLECHAT_" + key + "_RPC_KEY"]}
        result = api.post("/internal/" + route, headers=auth, json=body)
        if result.status_code != status:
            raise RuntimeError(f"{route} returned {result.status_code}, expected {status}")
        return result
    check("voip/verify", "WEB_CALL", voip, 403)
    owner = check("voip/verify", "VOIP", voip, 200).json()
    if owner != {"account_id": account, "session_id": sid}:
        raise RuntimeError("Wrong PushKit owner")
    check("calls/group-invite", "VOIP", group, 403)
    check("calls/group-invite", "WEB_CALL", group, 204)
"""


async def voip_check(stack, api, db, actor, web, first, account):
    sid = UUID(actor["X-Session-Id"])
    # The same synthetic foreground credential survives a service restart.
    secret = hashlib.sha256(b"fixture:" + sid.bytes).digest()
    digest = hashlib.sha256(b"voip-secret:" + sid.bytes + secret).digest()
    body = {"device_secret": secret.hex()}

    async def lookup():
        return await db.fetchrow(
            """SELECT id,secret_digest,digest,ciphertext,registered_at
               FROM voip_devices WHERE session_id=$1""",
            sid,
        )

    async def simulate_pushkit():
        # No APNs key or real address is needed to exercise a delayed callback.
        await db.execute(
            "UPDATE voip_devices SET digest=$2,ciphertext=$3 WHERE session_id=$1",
            sid,
            secrets.token_bytes(32),
            secrets.token_bytes(64),
        )

    if first:
        await request(api, "PUT", "voip-device", actor, 204, body=body)
        await simulate_pushkit()
    before = await lookup()
    require(
        before and before["secret_digest"] == digest and before["ciphertext"] is not None,
        "Lost foreground credential or PushKit binding",
    )
    await stack.compose("exec", "-T", "calls", "python", "-c", CALLS_RPC, str(sid), str(account))
    await request(api, "PUT", "voip-device", web, 403, "forbidden", body)
    await request(api, "PUT", "voip-device", actor, 422, "invalid_request", {"device_secret": "ab"})
    await request(
        api,
        "PUT",
        "voip-device",
        actor,
        503,
        "push_unavailable",
        body | {"token": secrets.token_hex(32)},
    )
    await request(api, "PUT", "voip-device", actor, 204, body=body)
    require(await lookup() == before, "Pending token overwrote the PushKit registration")
    await request(api, "PUT", "voip-device", actor, 204, body=body | {"token": None})
    row = await lookup()
    require(
        row
        and row["id"] == before["id"]
        and row["secret_digest"] == digest
        and row["digest"] is None
        and row["ciphertext"] is None,
        "Null token did not clear just the PushKit address",
    )
    await request(api, "DELETE", "voip-device", actor, 204)
    require(await lookup() is None, "VoIP removal retained a credential")
    if first:
        await request(api, "PUT", "voip-device", actor, 204, body=body)
        await simulate_pushkit()


async def activity_check(api, db, actor, other, web, account):
    sid, binding = UUID(actor["X-Session-Id"]), uuid4()
    room, endpoint, seat = uuid4(), uuid4(), uuid4()
    route = f"call-activities/{binding}"
    body = {
        "room_id": str(room),
        "endpoint_id": str(endpoint),
        "seat_id": str(seat),
        "token": secrets.token_hex(32),
        "version": 1,
    }
    await request(api, "PUT", route, web, 403, "forbidden", body)
    await request(api, "PUT", route, actor, 422, "invalid_request", body | {"version": 0})
    await request(api, "PUT", route, actor, 503, "push_unavailable", body)
    await db.execute(
        """INSERT INTO call_activities(id,account_id,session_id,room_id,endpoint_id,seat_id,
                   version,digest,ciphertext,expires_at)
           VALUES($1,$2,$3,$4,$5,$6,1,$7,$8,now()+interval '30 minutes')""",
        binding,
        account,
        sid,
        room,
        endpoint,
        seat,
        secrets.token_bytes(32),
        secrets.token_bytes(64),
    )
    lookup = "SELECT 1 FROM call_activities WHERE id=$1"
    await request(api, "DELETE", route, other, 204)
    require(await db.fetchval(lookup, binding), "Another session removed a Live Activity")
    await request(api, "DELETE", route, actor, 204)
    require(not await db.fetchval(lookup, binding), "Live Activity was not removed")


async def http_check(stack, api, data, before=None):
    require(
        re.fullmatch("sc-load-[0-9a-f]{16}", stack.name)
        and stack.env.get("COMPOSE_PROJECT_NAME") == stack.name
        and len(data[0]) == 300,
        "Expected an isolated Notifications fixture",
    )
    identity, db = stack.databases["identity"], stack.databases["notifications"]
    web, ios, voip, activity = [h | {"X-User-Activity": "1"} for h in data[0][201:205]]
    ids = [UUID(h["X-Session-Id"]) for h in (web, ios, voip, activity)]

    async def handoff():
        return await db.fetchrow(
            """SELECT w.revision,v.id,v.secret_digest,v.digest,v.ciphertext,v.registered_at
               FROM web_push_state w CROSS JOIN voip_devices v
               WHERE w.session_id=$1 AND v.session_id=$2""",
            ids[0],
            ids[2],
        )

    first = before is None
    if first:
        await verify_callback(stack)
    else:
        require(
            await handoff() == before,
            "Web revision or PushKit credential changed during restart",
        )
    # Make all four sessions old enough to observe even a single accidental touch.
    rows = await identity.fetch(
        """UPDATE sessions s SET client=CASE WHEN s.id=$1 THEN 'web' ELSE 'ios' END,
                  created_at=now()-interval '10 minutes',last_user_activity_at=now()-interval '2 minutes'
           FROM accounts a WHERE s.account_id=a.id AND s.id=ANY($2::uuid[])
             AND a.login IN ('load0201','load0202','load0203','load0204')
           RETURNING s.id,s.account_id,s.last_user_activity_at""",
        ids[0],
        ids,
    )
    require(len(rows) == 4, "Missing synthetic Notifications clients")
    accounts = {row["id"]: row["account_id"] for row in rows}
    web.update(
        {
            "X-SimpleChat-Client": "web",
            "Cookie": "__Host-sc-access=" + web.pop("Authorization").removeprefix("Bearer "),
            "Origin": stack.env["SIMPLECHAT_WEB_ORIGIN"],
            "X-CSRF-Protection": "1",
        }
    )
    point = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    await web_check(api, db, web, accounts[ids[0]], first, point)
    await device_check(api, db, ios, web, accounts[ids[1]], point)
    await voip_check(stack, api, db, voip, web, first, accounts[ids[2]])
    await activity_check(api, db, activity, ios, web, accounts[ids[3]])
    require(
        await identity.fetchval(
            "SELECT count(*) FROM sessions WHERE id=ANY($1::uuid[]) AND last_user_activity_at=$2",
            ids,
            rows[0]["last_user_activity_at"],
        )
        == 4,
        "Passive Notifications requests refreshed user activity",
    )
    if first:
        # Keep the comparison local to this disposable project, outside report metadata.
        saved = await handoff()
        require(saved, "Missing state before Notifications restart")
        return saved
