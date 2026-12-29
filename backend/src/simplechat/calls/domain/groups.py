"""One meeting, with separate link, account, endpoint and SFU lifetimes."""

from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from typing import Literal
from uuid import UUID, uuid4

from simplechat.shared.errors import AppError

type Access = Literal["members", "accounts", "guests"]
type Media = Literal["audio", "video"]
type Role = Literal["owner", "admin", "member"]

DAY = 86400
RESERVE = 30
WAIT = 120
AUTH = 25
QUEUE = 24


def digest(code: str) -> str:
    return sha256(code.encode()).hexdigest()


@dataclass(frozen=True)
class Principal:
    account: UUID | None
    session: UUID
    guest: str = ""
    link: str = ""

    @property
    def key(self) -> str:
        return str(self.account or self.session)


@dataclass
class AccessRecord:
    name: str
    membership: UUID | None = None
    role: Role | None = None
    blocked: bool = False
    muted: bool = False


@dataclass
class Invitation:
    sender: UUID
    membership: UUID | None
    expires: float
    job: UUID = field(default_factory=uuid4)


@dataclass
class Seat:
    session: UUID
    account: UUID | None
    name: str
    endpoint: UUID
    membership: UUID | None
    expires: float
    id: UUID = field(default_factory=uuid4)
    state: Literal["waiting", "approved", "connected"] = "waiting"
    role: Role | None = None
    link: str = ""
    authorized: float = 0

    @property
    def key(self) -> str:
        return str(self.account or self.session)

    def valid_for(self, record: AccessRecord) -> bool:
        # A seat admitted as a member stays bound to that membership. An
        # external participant may join the group during the conversation.
        if self.membership:
            return self.membership == record.membership
        return record.membership is not None or not record.blocked

    def update_profile(self, record: AccessRecord) -> None:
        self.name = record.name
        self.role = record.role
        self.membership = record.membership
        if self.membership:
            self.link = ""


@dataclass
class Meeting:
    id: UUID
    creator: UUID
    host: UUID
    chat: UUID | None
    access: Access
    media: Media
    approval: bool
    created: float
    limit: int
    link: str
    link_until: float
    revision: int = 0
    started: float = 0
    orphaned: float = 0
    locked: bool = False
    ended: bool = False
    seats: dict[str, Seat] = field(default_factory=dict)
    banned: set[str] = field(default_factory=set)
    invited: dict[str, Invitation] = field(default_factory=dict)
    declined: dict[str, float] = field(default_factory=dict)
    screen: UUID | None = None
    viewers: set[UUID] = field(default_factory=set)
    requests: set[UUID] = field(default_factory=set)
    commands: dict[str, str] = field(default_factory=dict)

    def valid_link(self, hashed: str, now: float) -> bool:
        return bool(self.link and now < self.link_until and compare_digest(hashed, self.link))

    def host_for(self, account: UUID | None, role: Role | None) -> bool:
        if self.chat:
            return role in {"owner", "admin"}
        return account == self.host

    def participant(self, pid: UUID | None) -> Seat:
        for seat in self.seats.values():
            if seat.id == pid:
                return seat
        raise AppError("room_unavailable", 404)

    def clear_screen(self) -> None:
        self.screen = None
        self.viewers.clear()
        self.requests.clear()

    def remove(self, key: str) -> None:
        seat = self.seats.pop(key)
        if seat.id == self.screen:
            self.clear_screen()
        self.viewers.discard(seat.id)
        self.requests.discard(seat.id)

    def expire(self, now: float) -> None:
        for key, seat in list(self.seats.items()):
            if seat.expires <= now or (
                seat.state != "connected" and seat.link and not self.valid_link(seat.link, now)
            ):
                self.remove(key)
        self.invited = {k: v for k, v in self.invited.items() if v.expires > now}
        self.declined = {k: v for k, v in self.declined.items() if v > now}
        live = self.connected()
        if not self.started:
            self.ended |= now >= self.created + DAY
        elif not live:
            self.ended = True
        elif any(self.host_for(p.account, p.role) for p in live):
            self.orphaned = 0
        else:
            self.orphaned = self.orphaned or now
            self.ended |= now >= self.orphaned + WAIT

    def connected(self) -> list[Seat]:
        return [s for s in self.seats.values() if s.state == "connected"]

    def admission_deadline(self, seat: Seat) -> float:
        # A decision doesn't extend the invitation or the link that granted access.
        if seat.link:
            return min(seat.expires, self.link_until)
        if not seat.membership and (invite := self.invited.get(seat.key)):
            return min(seat.expires, invite.expires)
        return seat.expires

    def cancel_pending(self, links_only: bool = False) -> None:
        for key, seat in list(self.seats.items()):
            if seat.state != "connected" and (not links_only or seat.link):
                self.remove(key)

    def join(
        self, actor: Principal, rights: AccessRecord, endpoint: UUID, via: str, now: float
    ) -> Seat:
        host = self.host_for(actor.account, rights.role)
        seat = self.seats.get(actor.key)
        if not self.started:
            raise AppError("room_pending", 409)
        if actor.key in self.declined:
            raise AppError("room_denied", 403)
        if seat:
            if seat.session != actor.session or seat.endpoint != endpoint:
                raise AppError("room_busy", 409)
            seat.update_profile(rights)
            if seat.state in {"connected", "waiting"}:
                return seat
        if not host and (self.locked or self.orphaned):
            raise AppError("room_locked", 403)
        if not seat:
            seat = Seat(
                actor.session,
                actor.account,
                rights.name,
                endpoint,
                rights.membership,
                now + WAIT,
                role=rights.role,
                link=via,
            )
            if not host and not rights.membership and (self.approval or not actor.account):
                if len(self.seats) - len(self.connected()) >= QUEUE:
                    raise AppError("room_limited", 429)
                self.seats[actor.key] = seat
                return seat
        if len(self.connected()) >= self.limit:
            raise AppError("room_full", 409)
        seat.expires = now + RESERVE
        seat.authorized = now
        seat.state = "connected"
        self.seats[actor.key] = seat
        return seat

    def moderate(self, action: str, target: UUID | None, role: Role | None, now: float) -> None:
        person = self.participant(target)
        if action in {"approve", "reject"}:
            if person.state != "waiting":
                raise AppError("room_conflict", 409)
            if action == "approve":
                person.state = "approved"
                person.expires = now + RESERVE
                return
            self.remove(person.key)
            self.declined[person.key] = now + WAIT
            return
        elif action == "transfer":
            if self.chat or person.state != "connected" or not person.account:
                raise AppError("room_denied", 403)
            self.host = person.account
            self.invited.clear()
            return
        elif action == "kick":
            if (self.chat and person.role in {"admin", "owner"} and role != "owner") or (
                person.role == "owner" or (not self.chat and person.account == self.host)
            ):
                raise AppError("room_denied", 403)
        else:
            raise AppError("room_denied", 403)
        self.remove(person.key)
        self.banned.add(person.key)

    def share(self, actor: Seat, action: str, enabled: bool, target: UUID | None) -> None:
        if action == "screen":
            if self.screen and self.screen != actor.id:
                raise AppError("room_conflict", 409)
            if enabled:
                self.screen = actor.id
            else:
                self.clear_screen()
        elif action == "watch" and self.screen and self.screen != actor.id:
            if enabled and actor.id not in self.viewers:
                self.requests.add(actor.id)
            elif not enabled:
                self.requests.discard(actor.id)
                self.viewers.discard(actor.id)
        elif (
            action == "allow"
            and self.screen == actor.id
            and target
            and (target in self.requests or (not enabled and target in self.viewers))
        ):
            self.requests.discard(target)
            if enabled:
                self.viewers.add(target)
            else:
                self.viewers.discard(target)
        else:
            raise AppError("room_denied", 403)
