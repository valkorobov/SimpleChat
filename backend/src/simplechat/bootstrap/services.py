"""One object graph per request, with one shared database transaction boundary."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import inbox_metrics
from simplechat.bootstrap.settings import Settings
from simplechat.shared.database import SqlUnitOfWork
from simplechat.shared.runtime import RandomIds, SystemClock

if TYPE_CHECKING:
    from simplechat.media.infrastructure.storage import Storage
    from simplechat.notifications.infrastructure.apns import APNs
    from simplechat.notifications.infrastructure.webpush import WebPush


class Services:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        storage: Storage | None = None,
        apns: APNs | None = None,
        web_push: WebPush | None = None,
    ) -> None:
        service = settings.service
        self.uow = uow = SqlUnitOfWork(session)
        ids, clock = RandomIds(), SystemClock()
        if service == "notifications":
            from simplechat.bootstrap import notifications
            from simplechat.calls.infrastructure.config import CallPilot
            from simplechat.notifications.application.use_cases import NotificationService
            from simplechat.notifications.application.web import WebPolicy

            push = notifications.store(session, settings.push_key)
            calls = CallPilot.load()
            self.notifications = NotificationService(
                uow,
                push,
                enabled=apns is not None,
                web=web_push.policy if web_push else WebPolicy(),
                web_call_push=calls.supports if calls.web_call_push else None,
            )
        if service not in {"identity", "chat", "chat-read"}:
            return
        from simplechat.bootstrap.journal import ServiceJournal

        reader = service == "chat-read"
        journal = ServiceJournal(session, "chat" if reader else service)
        if service == "identity":
            from simplechat.identity.application.use_cases import AccountService
            from simplechat.identity.application.use_cases.approvals import ApprovalService
            from simplechat.identity.application.use_cases.factors import FactorService
            from simplechat.identity.application.use_cases.recovery import RecoveryService
            from simplechat.identity.application.use_cases.security import SecurityService
            from simplechat.identity.application.use_cases.sessions import SessionService
            from simplechat.identity.domain.profile import ProfilePolicy
            from simplechat.identity.infrastructure.integrations import (
                Argon2Passwords,
                InviteSecrets,
            )
            from simplechat.identity.infrastructure.integrations.factors import FactorCrypto
            from simplechat.identity.infrastructure.integrations.sessions import TokenSecrets
            from simplechat.identity.infrastructure.persistence.approvals import SqlApprovals
            from simplechat.identity.infrastructure.persistence.factors import SqlFactorStore
            from simplechat.identity.infrastructure.persistence.recovery import SqlRecoveryStore
            from simplechat.identity.infrastructure.persistence.repositories import SqlAccountStore
            from simplechat.identity.infrastructure.persistence.security import SqlSecurityStore
            from simplechat.identity.infrastructure.persistence.sessions import SqlSessionStore

            self.security = SecurityService(
                uow,
                SqlSecurityStore(session, settings.failed_logins, settings.unusual_activity),
                journal,
                clock,
            )
            self.accounts = AccountService(
                uow,
                SqlAccountStore(session),
                Argon2Passwords(),
                InviteSecrets(),
                clock,
                ids,
                security=self.security,
                policy=ProfilePolicy.load(),
                changes=journal,
            )
            self.sessions = SessionService(
                uow,
                SqlSessionStore(session),
                TokenSecrets(settings.refresh_key),
                clock,
                ids,
                security=self.security,
            )
            recovery = SqlRecoveryStore(session)
            self.factors = FactorService(
                uow,
                SqlFactorStore(session),
                FactorCrypto(settings.refresh_key, settings.web_origin),
                recovery,
                self.accounts,
                self.accounts.passwords,
                self.sessions,
                self.security,
                clock,
                ids,
                SqlApprovals(session),
            )
            self.approvals = ApprovalService(self.factors)
            self.recovery = RecoveryService(self.factors, recovery)
            return

        from simplechat.bootstrap.directory import Directory, RemoteSecurity
        from simplechat.bootstrap.forwarding import ForwardStore
        from simplechat.conversations.application.use_cases import ConversationService
        from simplechat.conversations.infrastructure.integrations import (
            PersonalChangesAdapter,
            PreviewAdapter,
            ProfileAdapter,
            SecurityPreviewAdapter,
        )
        from simplechat.conversations.infrastructure.persistence.repository import (
            SqlConversationRepository,
        )
        from simplechat.media.application.use_cases import MediaService
        from simplechat.media.infrastructure.integrations import AccessAdapter
        from simplechat.media.infrastructure.persistence.repository import SqlMediaStore
        from simplechat.messaging.application.use_cases import MessagingService
        from simplechat.messaging.infrastructure.integrations import (
            AttachmentAdapter,
            ConversationAdapter,
            JournalAdapter,
        )
        from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore

        profiles = Directory(session)
        messages = SqlMessageStore(session)
        self.conversations = ConversationService(
            uow,
            SqlConversationRepository(session),
            ProfileAdapter(profiles),
            PreviewAdapter(messages),
            PersonalChangesAdapter(journal),
            clock,
            ids,
            system=None if reader else SecurityPreviewAdapter(RemoteSecurity()),
            prepare_profiles=None if reader else profiles.prepare,
            inbox_stage=inbox_metrics.stage,
        )
        self.media = MediaService(
            uow,
            SqlMediaStore(session),
            None if reader else storage,
            AccessAdapter(self.conversations, journal),
            clock,
            ids,
        )
        self.conversations.media = self.media
        self.messaging = MessagingService(
            uow,
            ConversationAdapter(self.conversations, profiles),
            messages,
            JournalAdapter(journal),
            clock,
            ids,
            AttachmentAdapter(self.media),
            prepare_mentions=None if reader else profiles.refresh_members,
            forwarding=ForwardStore(session),
        )
        if reader:
            return

        from simplechat.conversations.application.use_cases.groups import GroupService
        from simplechat.conversations.infrastructure.persistence.groups import SqlGroups

        self.groups = GroupService(
            uow,
            SqlGroups(session),
            self.conversations,
            self.conversations.profiles,
            self.conversations.previews,
            journal,
            clock,
            ids,
            self.media,
            prepare_profiles=profiles.prepare,
            refresh_members=profiles.refresh_members,
        )
