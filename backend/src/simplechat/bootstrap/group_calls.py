"""Coordinate the room policy, access RPCs, Redis transitions and LiveKit."""

import asyncio
import secrets
from datetime import UTC, datetime
from time import monotonic, time
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from redis.exceptions import RedisError

from simplechat.bootstrap import transport
from simplechat.calls.api.group_models import (
    Action,
    CreateMeeting,
    GroupCommand,
    GroupGuest,
    GroupPerson,
    GroupPreview,
    GroupResult,
    GroupTicket,
    GroupView,
    GuestKey,
)
from simplechat.calls.domain.groups import (
    AUTH,
    DAY,
    RESERVE,
    AccessRecord,
    Invitation,
    Meeting,
    Principal,
    Seat,
    digest,
)
from simplechat.calls.infrastructure.groups import Rooms, codec
from simplechat.calls.infrastructure.livekit import LiveKit
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

_records = TypeAdapter(dict[UUID, AccessRecord])
_principal = TypeAdapter(Principal)


async def rights(
    room: Meeting, accounts: set[UUID], *, audience: bool = False, host: UUID | None = None
) -> dict[UUID, AccessRecord]:
    data = await transport.post(
        "chat",
        "/internal/calls/group-rights",
        {
            "accounts": list(accounts),
            "organizer": host or room.host,
            "chat": room.chat,
            "audience": audience,
        },
    )
    return _records.validate_python(data)


def preview(room: Meeting) -> GroupPreview:
    return GroupPreview(
        id=room.id,
        access=room.access,
        media=room.media,
        approval=room.approval,
        state="active" if room.started else "pending",
    )


def view(room: Meeting, actor: Principal, info: AccessRecord, endpoint: UUID | None) -> GroupView:
    host = room.host_for(actor.account, info.role)
    seat = room.seats.get(actor.key)
    if seat and (seat.session != actor.session or seat.endpoint != endpoint):
        seat = None
    inside = bool(seat and seat.state == "connected")
    roster = room.connected()

    def person(p: Seat) -> GroupPerson:
        return GroupPerson(
            id=p.id, name=p.name, guest=p.account is None, host=room.host_for(p.account, p.role)
        )

    return GroupView(
        **preview(room).model_dump(),
        chat_id=room.chat if info.membership else None,
        started_at=datetime.fromtimestamp(room.started, UTC) if room.started else None,
        locked=room.locked or bool(room.orphaned),
        has_link=bool(room.link and room.link_until > time()),
        limit=room.limit,
        count=len(roster),
        host=host,
        self_id=seat.id if seat else None,
        admission_expires_at=datetime.fromtimestamp(room.admission_deadline(seat), UTC)
        if seat and not inside
        else None,
        status=seat.state if seat else "outside",
        participants=[person(p) for p in roster] if inside or host or info.membership else [],
        waiting=[person(p) for p in room.seats.values() if p.state == "waiting"] if host else [],
        screen_id=room.screen if inside else None,
        viewers=list(room.viewers) if inside else [],
        requests=list(room.requests)
        if seat and seat.id == room.screen
        else ([seat.id] if seat and seat.id in room.requests else []),
        revision=room.revision,
    )


class GroupCalls:
    def __init__(self, store: Rooms, sfu: LiveKit) -> None:
        self.store = store
        self.sfu = sfu
        self.config = sfu.config
        self.activities: set[asyncio.Task[None]] = set()

    def admission_changes(self, room: Meeting, old: Meeting) -> None:
        # A seat id identifies one request, including through token rotation.
        # No polling, event for a raw revision, or fan-out to chat membership.
        if not self.config.call_activities:
            return
        changed = []
        for key, seat in old.seats.items():
            if not seat.account or seat.state == "connected":
                continue
            current = room.seats.get(key)
            if room.ended or not current or current.id != seat.id or current.state != seat.state:
                changed.append(seat.id)
        if not changed:
            return
        if len(self.activities) >= 8:
            telemetry.metrics.calls.add(1, {"event": "activity_busy"})
            return

        async def send() -> None:
            try:
                await transport.post(
                    "notifications", "/internal/calls/activity-changed", {"seats": changed}
                )
            except Exception as error:
                telemetry.failure("calls.activity_changed", error)

        task = asyncio.create_task(send())
        self.activities.add(task)
        task.add_done_callback(self.activities.discard)

    async def close(self) -> None:
        for task in self.activities:
            task.cancel()
        await asyncio.gather(*self.activities, return_exceptions=True)
        await self.sfu.close()

    def enabled(self) -> None:
        if not self.config.enabled:
            raise AppError("room_unavailable", 404)

    def supports(self, room: Meeting) -> bool:
        return (
            self.config.enabled
            and self.config.creator(room.creator, room.chat)
            and (room.access != "guests" or self.config.guests)
            and (not room.chat or room.access == "members" or self.config.external)
            and (room.media != "video" or self.config.video)
        )

    async def lookup(self, code: str) -> Meeting:
        self.enabled()
        room, _ = await self.store.get(UUID(code[:32]))
        room.expire(time())
        if room.ended or not self.supports(room) or not room.valid_link(digest(code), time()):
            raise AppError("room_unavailable", 404)
        return room

    async def guest(self, data: GroupGuest) -> GuestKey:
        room = await self.lookup(data.code)
        if room.access != "guests" or room.locked:
            raise AppError("room_unavailable", 404)
        await self.store.limit("guests:" + str(room.id), 30)
        token = secrets.token_hex(32)
        actor = Principal(None, uuid4(), data.name, digest(data.code))
        await self.store.db.set(
            self.store.prefix + "guest:" + digest(token), _principal.dump_json(actor), ex=DAY
        )
        return GuestKey(guest_token=token)

    async def guest_actor(self, token: str) -> Principal:
        if len(token) == 64 and token.isascii():
            data = await self.store.db.get(self.store.prefix + "guest:" + digest(token))
            if data:
                return _principal.validate_json(data)
        raise AppError("room_denied", 403)

    def code(self, room_id: UUID, actor: Principal, request: UUID) -> str:
        return room_id.hex + self.config.derive(f"link/{room_id}/{actor.session}/{request}")[:32]

    async def create(self, actor: Principal, data: CreateMeeting) -> GroupResult:
        self.enabled()
        if actor.account is None or (data.chat_id is None and data.access == "members"):
            raise AppError("room_denied", 403)
        await self.store.limit("create:" + actor.key, 10)
        now = time()
        uid = uuid4()
        code = self.code(uid, actor, data.request_id)
        room = Meeting(
            uid,
            actor.account,
            actor.account,
            data.chat_id,
            data.access,
            data.media,
            data.approval,
            now,
            self.config.limit,
            digest(code),
            now + DAY,
        )
        if not self.supports(room):
            raise AppError("room_denied", 403)
        permission = (await rights(room, {actor.account})).get(actor.account)
        if (
            not permission
            or not room.host_for(actor.account, permission.role)
            or (data.chat_id and permission.membership != data.membership_id)
        ):
            raise AppError("room_denied", 403)
        if not await self.sfu.ready():
            raise AppError("room_unavailable", 503)
        actual = await self.store.create(room, self.config.maximum, data.request_id)
        existing, _ = await self.store.get(actual)
        code = self.code(actual, actor, data.request_id)
        if (
            existing.chat != room.chat
            or not self.supports(existing)
            or not existing.host_for(actor.account, permission.role)
        ):
            raise AppError("room_conflict", 409)
        if existing.valid_link(digest(code), now) and (
            existing.approval,
            existing.media,
            existing.access,
        ) != (
            room.approval,
            room.media,
            room.access,
        ):
            raise AppError("room_conflict", 409)
        return GroupResult(
            room=view(existing, actor, permission, None),
            code=code if existing.valid_link(digest(code), now) else None,
        )

    async def authorize(
        self, room: Meeting, actor: Principal, cmd: GroupCommand
    ) -> tuple[AccessRecord, str]:
        if not self.supports(room) or room.ended:
            raise AppError("room_unavailable", 404)
        if actor.key in room.banned:
            raise AppError("room_denied", 403)
        seat = room.seats.get(actor.key)
        retained = bool(seat and seat.session == actor.session and seat.state == "connected")
        if actor.account:
            record = (await rights(room, {actor.account})).get(actor.account)
            if not record or (record.blocked and not record.membership):
                raise AppError("room_denied", 403)
            if seat and not seat.valid_for(record):
                raise AppError("room_denied", 403)
            if record.membership or room.host_for(actor.account, record.role):
                return record, ""
            if room.access == "members":
                raise AppError("room_unavailable", 404)
            if retained:
                return record, ""
            invite = room.invited.get(actor.key)
            if invite and not invite.membership and self.config.invites:
                current = await rights(room, {actor.account, invite.sender}, host=invite.sender)
                sender, target = current.get(invite.sender), current.get(actor.account)
                if (
                    sender
                    and room.host_for(invite.sender, sender.role)
                    and target
                    and not target.muted
                    and not target.blocked
                ):
                    return record, ""
            link = digest(cmd.code or "")
        else:
            if room.access != "guests":
                raise AppError("room_denied", 403)
            record = AccessRecord(actor.guest)
            link = actor.link
        if seat and seat.session == actor.session and seat.link:
            link = seat.link
        if not retained and not room.valid_link(link, time()):
            raise AppError("room_unavailable", 404)
        return record, link

    async def invite(self, room: Meeting, actor: Principal, target: UUID | None) -> Invitation:
        if (
            not self.config.invites
            or not actor.account
            or not target
            or target == actor.account
            or not room.started
            or room.locked
            or room.orphaned
        ):
            raise AppError("room_denied", 403)
        await self.store.limit("invite:" + actor.key, 15)
        info = (await rights(room, {target}, host=actor.account)).get(target)
        if (
            not info
            or info.blocked
            or info.muted
            or str(target) in room.banned
            or (room.access == "members" and not info.membership)
        ):
            raise AppError("room_denied", 403)
        invite = Invitation(actor.account, info.membership, time() + 120)
        room.invited[str(target)] = invite
        return invite

    async def execute(
        self, uid: UUID, actor: Principal, action: Action, cmd: GroupCommand
    ) -> GroupResult:
        self.enabled()
        if action != "snapshot":
            await self.store.limit("command:" + actor.key, 60)
        for _ in range(8):
            room, before = await self.store.get(uid)
            now = time()
            room.expire(now)
            if (
                action == "snapshot"
                and actor.key in room.declined
                and not room.ended
                and self.supports(room)
            ):
                # Only reveal the outcome to the applicant. Never return the roster.
                denied = view(room, actor, AccessRecord(""), None)
                denied.status = "rejected"
                denied.count = 0
                return GroupResult(room=denied)
            info, via = await self.authorize(room, actor, cmd)
            if action == "snapshot":
                return GroupResult(room=view(room, actor, info, cmd.endpoint_id))
            host = room.host_for(actor.account, info.role)
            if action not in {"join", "leave", "screen", "allow", "watch"} and not host:
                raise AppError("room_denied", 403)
            me = room.seats.get(actor.key)
            own = me and me.endpoint == cmd.endpoint_id and me.session == actor.session
            key = f"{actor.key}/{cmd.request_id}"
            expected = cmd.expected_approved_seat_id
            # Keep replay fingerprints compatible with commands saved before this field.
            fingerprint = digest(
                action
                + cmd.model_dump_json(
                    exclude={"expected_approved_seat_id"} if expected is None else None
                )
            )
            replay = cmd.request_id and key in room.commands
            if replay and room.commands[key] != fingerprint:
                raise AppError("room_conflict", 409)
            deadline = None
            if expected is not None:
                # Check in every CAS attempt. An expired tap can't create another
                # application, even if a valid invitation still grants access.
                if (
                    action != "join"
                    or not me
                    or not own
                    or me.id != expected
                    or me.state != ("connected" if replay else "approved")
                ):
                    raise AppError("room_conflict", 409)
                deadline = me.expires if replay else room.admission_deadline(me)
            code = None
            rtc = None
            invitation = None
            if replay and action not in {"join", "start"}:
                if action == "link" and cmd.request_id:
                    code = self.code(uid, actor, cmd.request_id)
                    if not room.valid_link(digest(code), now):
                        code = None
                return GroupResult(room=view(room, actor, info, cmd.endpoint_id), code=code)
            if cmd.revision is not None and cmd.revision != room.revision:
                raise AppError("room_conflict", 409)
            if action in {"join", "start"}:
                if not cmd.endpoint_id or (replay and not own):
                    raise AppError("room_conflict", 409)
                if not await self.sfu.ready():
                    raise AppError("room_unavailable", 503)
                if action == "start" and not room.started:
                    room.started = now
                seat = room.join(actor, info, cmd.endpoint_id, via, now)
                if seat.state == "connected":
                    rtc = GroupTicket(url=self.config.url, token=self.sfu.ticket(room, seat))
            elif action == "leave":
                if me and not own:
                    raise AppError("room_busy", 409)
                if me:
                    room.remove(actor.key)
            elif action == "end":
                room.ended = True
            elif action in {"kick", "transfer", "reject", "approve"}:
                await self.verify_target(room, cmd.target)
                room.moderate(action, cmd.target, info.role, now)
            elif action == "mute":
                await self.verify_target(room, cmd.target)
                target = room.participant(cmd.target)
                if target.state != "connected" or (
                    info.role == "admin" and target.role in {"admin", "owner"}
                ):
                    raise AppError("room_denied", 403)
                await self.sfu.mute(room, target.id)
            elif action == "lock":
                room.locked = bool(cmd.enabled)
                if room.locked:
                    room.cancel_pending()
                    room.invited.clear()
            elif action in {"link", "revoke"}:
                room.cancel_pending(links_only=True)
                room.link = ""
                if action == "link":
                    code = self.code(uid, actor, cmd.request_id or uuid4())
                    room.link = digest(code)
                    room.link_until = now + DAY
            elif action == "invite":
                invitation = await self.invite(room, actor, cmd.account_id)
            elif action in {"screen", "watch", "allow"}:
                if not self.config.screen or not me or not own or me.state != "connected":
                    raise AppError("room_denied", 403)
                room.share(me, action, bool(cmd.enabled), cmd.target)
            room.expire(now)
            if cmd.request_id:
                if len(room.commands) >= 128:
                    room.commands.pop(next(iter(room.commands)))
                room.commands[key] = fingerprint
            if not await self.store.save(
                room,
                before,
                action in {"join", "start", "approve", "invite", "link"},
                deadline=deadline,
            ):
                continue
            await self.changed(room, codec.validate_json(before))
            if invitation:
                await transport.post(
                    "notifications",
                    "/internal/calls/group-invite",
                    {
                        "room_id": room.id,
                        "account_id": cmd.account_id,
                        "sender": actor.account,
                        "job_id": invitation.job,
                        "membership_id": invitation.membership,
                    },
                )
            telemetry.metrics.calls.add(1, {"event": "group_" + action})
            if room.ended or action == "leave":
                return GroupResult(room=None)
            return GroupResult(room=view(room, actor, info, cmd.endpoint_id), code=code, rtc=rtc)
        raise AppError("room_conflict", 409)

    async def verify_target(self, room: Meeting, target: UUID | None) -> None:
        # A concurrent promotion must take effect before the next background sweep.
        participant = room.participant(target)
        if participant.account:
            record = (await rights(room, {participant.account})).get(participant.account)
            if not record or not participant.valid_for(record):
                raise AppError("room_conflict", 409)
            participant.update_profile(record)

    async def changed(self, room: Meeting, old: Meeting) -> None:
        self.admission_changes(room, old)
        # A committed revocation must still invalidate the UI on an SFU outage.
        started = monotonic()
        try:
            await self.media_changes(room, old)
        finally:
            await self.notify(room, old)
        if room.ended or len(room.connected()) < len(old.connected()):
            telemetry.metrics.group_revoke.record(monotonic() - started)

    async def notify(self, room: Meeting, old: Meeting) -> None:
        participants = {p.key for r in (old, room) for p in r.seats.values() if p.account}
        participants.update({str(room.host), str(old.host), *room.invited, *old.invited})
        if room.chat and (
            room.ended
            or old.started != room.started
            or room.locked != old.locked
            or {s.id for s in old.connected()} != {s.id for s in room.connected()}
        ):
            try:
                audience = await rights(room, set(), audience=True)
                participants.update(str(k) for k, v in audience.items() if v.membership)
            except AppError as error:
                telemetry.failure("calls.group_audience", error)
        await self.store.notify(participants)

    async def media_changes(self, room: Meeting, old: Meeting) -> None:
        if room.ended:
            await self.sfu.rpc("DeleteRoom", room.id)
        else:
            ids = {p.id for p in room.connected()}
            for person in old.connected():
                if person.id not in ids:
                    await self.sfu.rpc("RemoveParticipant", room.id, identity=str(person.id))
            if (
                old.screen
                and old.viewers
                and old.screen in ids
                and (old.screen != room.screen or not room.viewers)
            ):
                await self.sfu.share(room, old.screen, False)
            if room.screen and room.viewers and (old.screen != room.screen or not old.viewers):
                await self.sfu.share(room, room.screen, True)

    async def admit(self, uid: UUID, pid: UUID, screen: bool, handshake: bool = False) -> bool:
        try:
            room, _ = await self.store.get(uid)
            p = room.participant(pid)
            if handshake and p.account:
                # Never restore a socket solely from cached SFU credentials.
                active, records = await asyncio.gather(
                    transport.post(
                        "identity", "/internal/calls/group-live", {str(p.session): str(p.account)}
                    ),
                    rights(room, {p.account}),
                )
                info = records.get(p.account)
                if str(p.session) not in active or not info or not p.valid_for(info):
                    return False
                # A kick may have committed while the policy calls were in flight.
                room, _ = await self.store.get(uid)
                p = room.participant(pid)
        except AppError:
            return False
        return (
            self.supports(room)
            and p.state == "connected"
            and p.expires > time()
            and p.authorized + AUTH > time()
            and (not screen or (self.config.screen and room.screen == p.id and bool(room.viewers)))
        )

    async def sweep(self, uid: UUID) -> None:
        room, before = await self.store.get(uid)
        if not room.started:
            return
        now = time()
        previous = codec.validate_json(before)
        room.expire(now)
        accounts = {p.account for p in room.seats.values() if p.account}
        bindings = {str(p.session): str(p.account) for p in room.seats.values() if p.account}
        try:
            records = await rights(room, accounts)
        except AppError as e:
            if e.status != 404:
                raise
            records = {}
            room.ended = True
        if not self.supports(room):
            room.ended = True
        live = (
            set(await transport.post("identity", "/internal/calls/group-live", bindings))
            if bindings
            else set()
        )
        connected = {p["identity"]: p for p in await self.sfu.audience(room)}
        for key, p in list(room.seats.items()):
            if p.account:
                info = records.get(p.account)
                if not info or not p.valid_for(info) or str(p.session) not in live:
                    room.remove(key)
                    if p.membership and (not info or p.membership != info.membership):
                        room.banned.add(key)
                    continue
                p.update_profile(info)
            if p.state == "connected":
                p.authorized = now
                if str(p.id) in connected:
                    p.expires = now + RESERVE
                elif room.screen == p.id:
                    room.clear_screen()
                else:
                    room.viewers.discard(p.id)
                    room.requests.discard(p.id)
        room.expire(time())
        if not await self.store.save(room, before):
            return
        if (
            room.ended
            or previous.seats.keys() != room.seats.keys()
            or previous.screen != room.screen
            or previous.viewers != room.viewers
            or previous.orphaned != room.orphaned
            or any(previous.seats[k].role != s.role for k, s in room.seats.items())
        ):
            await self.changed(room, previous)
        if not room.ended:
            # Repair a missed UpdateParticipant after a transient RoomService
            # failure or reconnect. Never grant from a stale moderation decision.
            for person in room.connected():
                actual = self.sfu.screen_permission(connected.get(str(person.id), {}))
                expected = self.config.screen and room.screen == person.id and bool(room.viewers)
                if actual is not None and actual != expected:
                    current, _ = await self.store.get(room.id)
                    if current.revision != room.revision:
                        return
                    await self.sfu.share(room, person.id, expected)

    async def refresh(self, uid: UUID) -> None:
        try:
            if await self.store.db.set(self.store.prefix + "sweep:" + str(uid), "1", ex=4, nx=True):
                async with asyncio.timeout(8):
                    await self.sweep(uid)
                telemetry.metrics.group_reconcile.add(1, {"result": "ok"})
        except (AppError, RedisError, TimeoutError, OSError) as exc:
            if isinstance(exc, AppError) and exc.status == 404:
                return
            telemetry.metrics.group_reconcile.add(1, {"result": "error"})
            telemetry.failure("calls.group_reconcile", exc)

    async def run(self) -> None:
        while True:
            try:
                rooms = await self.store.active()
                snapshots = await self.store.snapshots(rooms)
                active = [r for r in snapshots if r.started]
                telemetry.metrics.group_room.set(len(active), {"state": "active"})
                telemetry.metrics.group_room.set(len(snapshots) - len(active), {"state": "pending"})
                for state in ("waiting", "approved", "connected"):
                    count = sum(p.state == state for r in active for p in r.seats.values())
                    telemetry.metrics.group_participants.set(count, {"state": state})
                await asyncio.gather(*(self.refresh(r.id) for r in active))
            except (RedisError, TimeoutError, OSError) as exc:
                telemetry.failure("calls.group_sweep", exc)
            await asyncio.sleep(5)
