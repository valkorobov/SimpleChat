from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from simplechat.conversations.application.ports.inbound import ChatAccess, ChatItem, Peer
from simplechat.conversations.application.ports.outbound import (
    Avatars,
    PreviewReader,
    ProfileReader,
)
from simplechat.conversations.application.ports.outbound.groups import (
    GroupChanges,
    Groups,
    Invitation,
    Member,
    MembershipChange,
)
from simplechat.conversations.domain import DirectPair, Role
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork

from . import _item


def _recipients(members: dict[UUID, Member], initiator: UUID, subject: UUID) -> dict[UUID, UUID]:
    # Both operations read the group under its write lock before changing the roster.
    return {
        account: member.id
        for account, member in members.items()
        if account not in (initiator, subject) and not member.muted
    }


@dataclass(frozen=True)
class InviteView:
    invite_id: UUID
    chat_id: UUID
    title: str
    inviter: Peer
    recipient: Peer
    expires_at: datetime


@dataclass
class GroupService:
    uow: UnitOfWork
    store: Groups
    access: ChatAccess
    profiles: ProfileReader
    previews: PreviewReader
    changes: GroupChanges
    clock: Clock
    ids: Ids
    media: Avatars
    prepare_profiles: Callable[[set[UUID]], Awaitable[None]] | None = None
    refresh_members: Callable[[set[UUID]], Awaitable[None]] | None = None

    async def _change(
        self, chat: UUID, account: UUID | None = None, membership: MembershipChange | None = None
    ) -> None:
        seq = await self.store.advance(chat)
        await self.changes.append(
            chat,
            seq,
            "membership.changed" if account else "chat.updated",
            account or chat,
            membership=membership,
        )

    async def _notify(self, users: set[UUID]) -> None:
        for uid in users:
            await self.changes.user_changed(uid)

    async def _admin(self, actor: UUID, chat: UUID, mid: UUID) -> None:
        access = await self.access.authorize(actor, chat, mid, write=True)
        if not access.group or access.role == "member":
            raise AppError("forbidden", 403)

    async def _view(self, actor: UUID, chat: UUID) -> ChatItem:
        entry = await self.store.entry(actor, chat)
        preview = (await self.previews.previews(actor, {chat: entry.last_read_seq})).get(chat)
        if preview:
            sender = preview.message.sender_id
            authors = await self.profiles.profiles({sender})
            preview = replace(preview, message=replace(preview.message, author=authors.get(sender)))
        return _item(entry, None, preview)

    async def create(self, actor: UUID, title: str, description: str | None) -> ChatItem:
        if self.prepare_profiles:
            await self.prepare_profiles({actor})
        async with self.uow.transaction():
            now = self.clock.now()
            chat = self.ids.new()
            await self.store.create(chat, title, description, now)
            await self.store.add(chat, actor, self.ids.new(), "owner", 0, now)
            await self.changes.user_changed(actor)
            return await self._view(actor, chat)

    async def update(
        self,
        actor: UUID,
        chat: UUID,
        mid: UUID,
        title: str,
        description: str | None,
        change_description: bool,
    ) -> None:
        async with self.uow.transaction():
            await self._admin(actor, chat, mid)
            if not change_description:
                description = (await self.store.entry(actor, chat)).description
            await self.store.rename(chat, title, description)
            await self._change(chat)
            await self._notify(
                {i.recipient_id for i, _ in await self.store.pending(self.clock.now(), chat=chat)}
            )

    async def _expand(self, rows: list[tuple[Invitation, str]]) -> list[InviteView]:
        if not rows:
            return []
        profiles = await self.profiles.profiles(
            {uid for i, _ in rows for uid in (i.inviter_id, i.recipient_id)}
        )
        return [
            InviteView(
                i.id,
                i.chat_id,
                title,
                profiles[i.inviter_id],
                profiles[i.recipient_id],
                i.expires_at,
            )
            for i, title in rows
        ]

    async def members(
        self, actor: UUID, chat: UUID
    ) -> tuple[list[tuple[Peer, Role, UUID | None]], list[InviteView]]:
        # Mention suggestions must work while Kafka is delayed. Never wait
        # for Identity inside the snapshot. Recheck access after the RPC and
        # make one extra pass if a new person joined in the meantime.
        refreshed: set[UUID] = set()
        for attempt in range(3):
            async with self.uow.transaction(snapshot=True):
                grant = await self.access.authorize(actor, chat, None, write=False)
                if not grant.group:
                    raise AppError("chat_not_found", 404)
                members = await self.store.members(chat)
                invites = (
                    await self.store.pending(self.clock.now(), chat=chat)
                    if grant.role != "member"
                    else []
                )
                ids = set(members) | {
                    uid for i, _ in invites for uid in (i.inviter_id, i.recipient_id)
                }
                if not self.refresh_members or ids <= refreshed:
                    peers = await self.profiles.profiles(set(members))
                    avatars = await self.media.avatars(set(members), set())
                    people = [(peers[key], m.role, avatars.get(key)) for key, m in members.items()]
                    return people, await self._expand(invites)
            if attempt < 2:
                await self.refresh_members(ids)
                refreshed = ids
        raise AppError("service_unavailable", 503)

    async def invites(self, actor: UUID) -> list[InviteView]:
        async with self.uow.transaction(snapshot=True):
            return await self._expand(await self.store.pending(self.clock.now(), recipient=actor))

    async def invite(self, actor: UUID, chat: UUID, mid: UUID, target: UUID) -> InviteView:
        if self.prepare_profiles:
            await self.prepare_profiles({actor, target})
        if actor == target:
            raise AppError("already_member", 409)
        async with self.uow.transaction():
            locked = await self.store.lock_pair(DirectPair.between(actor, target))
            await self._admin(actor, chat, mid)
            if locked:
                raise AppError("blocked", 403)
            if target not in await self.profiles.profiles({target}):
                raise AppError("peer_not_found", 404)
            if target in await self.store.members(chat):
                raise AppError("already_member", 409)
            now = self.clock.now()
            pending = await self.store.pending(now, chat=chat, recipient=target)
            if not pending:
                item = await self.store.issue(
                    self.ids.new(), chat, actor, target, now + timedelta(days=7)
                )
                title = (await self.store.entry(actor, chat)).title or ""
                pending = [(item, title)]
                await self._notify({actor, target})
            return (await self._expand(pending))[0]

    async def revoke(self, actor: UUID, chat: UUID, mid: UUID, invite_id: UUID) -> None:
        async with self.uow.transaction():
            await self._admin(actor, chat, mid)
            invite = await self.store.invite(invite_id)
            if not invite or invite.chat_id != chat or invite.resolved_at:
                raise AppError("invite_not_found", 404)
            invite.resolved_at = self.clock.now()
            await self._notify({actor, invite.recipient_id, invite.inviter_id})

    async def _resolve(self, actor: UUID, invite_id: UUID, accept: bool) -> UUID:
        invite = await self.store.invite(invite_id)
        if not invite or invite.recipient_id != actor:
            raise AppError("invite_not_found", 404)
        chat = invite.chat_id
        blocked = await self.store.lock_pair(DirectPair.between(actor, invite.inviter_id))
        await self.store.lock(chat)
        invite = await self.store.invite(invite_id)
        now = self.clock.now()
        if not invite:
            raise AppError("invite_not_found", 404)
        members = await self.store.members(chat)
        if invite.resolved_at:
            if accept and actor in members and members[actor].id == invite.accepted_membership_id:
                return chat
            raise AppError("invite_not_found", 404)
        inviter = members.get(invite.inviter_id)
        if blocked or invite.expires_at <= now or not inviter or inviter.role == "member":
            raise AppError("invite_not_found", 404)
        if accept:
            if actor in members:
                raise AppError("already_member", 409)
            if len(members) >= 200:
                raise AppError("group_full", 409)
            last = (await self.previews.previews(actor, {chat: 0})).get(chat)
            mid = self.ids.new()
            await self.store.add(
                chat, actor, mid, "member", last.message.created_seq if last else 0, now
            )
            invite.accepted_membership_id = mid
            await self._change(
                chat,
                actor,
                MembershipChange("joined", mid, _recipients(members, invite.inviter_id, actor)),
            )
        invite.resolved_at = now
        await self._notify({actor, invite.inviter_id})
        return chat

    async def accept(self, actor: UUID, invite_id: UUID) -> ChatItem:
        async with self.uow.transaction():
            return await self._view(actor, await self._resolve(actor, invite_id, True))

    async def decline(self, actor: UUID, invite_id: UUID) -> None:
        async with self.uow.transaction():
            await self._resolve(actor, invite_id, False)

    async def role(self, actor: UUID, chat: UUID, mid: UUID, target: UUID, role: Role) -> None:
        async with self.uow.transaction():
            grant = await self.access.authorize(actor, chat, mid, write=True)
            if not grant.group or grant.role != "owner" or actor == target:
                raise AppError("forbidden", 403)
            members = await self.store.members(chat)
            if target not in members:
                raise AppError("member_not_found", 404)
            if members[target].role == role:
                return
            if role == "owner":
                members[actor].role = "admin"
                await self.store.flush()
            if role == "member":
                await self._notify(
                    await self.store.cancel(self.clock.now(), chat=chat, inviter=target)
                )
            members[target].role = role
            await self._change(chat, target)

    async def remove(
        self, actor: UUID, chat: UUID, mid: UUID, target: UUID | None = None, *, close: bool = False
    ) -> None:
        async with self.uow.transaction():
            grant = await self.access.authorize(actor, chat, mid, write=True)
            if not grant.group:
                raise AppError("forbidden", 403)
            members = await self.store.members(chat)
            now = self.clock.now()
            change = None
            if target is not None:
                if target == actor or grant.role == "member":
                    raise AppError("forbidden", 403)
                if target not in members:
                    raise AppError("member_not_found", 404)
                role = members[target].role
                if role == "owner" or (grant.role == "admin" and role != "member"):
                    raise AppError("forbidden", 403)
                change = MembershipChange(
                    "removed", members[target].id, _recipients(members, actor, target)
                )
            elif close:
                if grant.role != "owner":
                    raise AppError("forbidden", 403)
                if len(members) != 1:
                    raise AppError("group_not_empty", 409)
                await self.store.close(chat, now)
            elif grant.role == "owner":
                raise AppError("owner_required", 409)
            departing = target or actor
            await self.store.remove(members[departing], now)
            cancelled = await self.store.cancel(
                now, chat=chat, inviter=None if close else departing
            )
            await self._notify(cancelled | {departing})
            await self._change(chat, departing, change)

    async def preferences(
        self,
        actor: UUID,
        chat: UUID,
        mid: UUID,
        *,
        hidden: bool | None,
        archived: bool | None,
        pinned: bool | None,
        muted: bool | None,
    ) -> None:
        async with self.uow.transaction():
            grant = await self.access.authorize(actor, chat, mid, write=True)
            if grant.saved and (muted is not None or hidden is not None):
                raise AppError("invalid_preferences", 422)
            if (hidden and grant.group) or sum(
                bool(flag) for flag in (hidden, archived, pinned)
            ) > 1:
                raise AppError("invalid_preferences", 422)
            me = (await self.store.members(chat))[actor]
            if hidden is not None:
                me.hidden = hidden
            if archived is not None:
                me.archived = archived
            if muted is not None:
                me.muted = muted
            if pinned is not None:
                me.pinned_at = (me.pinned_at or self.clock.now()) if pinned else None
            if pinned:
                me.hidden = me.archived = False
            if archived or hidden:
                me.pinned_at = None
                me.hidden, me.archived = bool(hidden), bool(archived)
            await self.changes.user_changed(actor)

    async def blocks(self, actor: UUID) -> list[Peer]:
        async with self.uow.transaction(snapshot=True):
            peers = await self.profiles.profiles(await self.store.blocks(actor))
            return sorted(peers.values(), key=lambda p: p.username)

    async def block(self, actor: UUID, target: UUID, on: bool) -> None:
        if self.prepare_profiles:
            await self.prepare_profiles({actor, target})
        if actor == target:
            raise AppError("self_block", 422)
        async with self.uow.transaction():
            pair = DirectPair.between(actor, target)
            await self.store.lock_pair(pair)
            if target not in await self.profiles.profiles({target}):
                raise AppError("peer_not_found", 404)
            now = self.clock.now()
            await self.store.block(actor, target, on, now)
            if on:
                await self.store.cancel(now, pair=pair)
            await self._notify({actor, target})
