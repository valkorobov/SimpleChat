"""One object graph per request, with one shared database transaction boundary."""

from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import notifications
from simplechat.bootstrap.directory import Directory, RemoteSecurity
from simplechat.bootstrap.journal import ServiceJournal
from simplechat.bootstrap.settings import Settings
from simplechat.conversations.application.use_cases import ConversationService
from simplechat.conversations.application.use_cases.groups import GroupService
from simplechat.conversations.infrastructure.integrations import (
    PersonalChangesAdapter,
    PreviewAdapter,
    ProfileAdapter,
    SecurityPreviewAdapter,
)
from simplechat.conversations.infrastructure.persistence.groups import SqlGroups
from simplechat.conversations.infrastructure.persistence.repository import SqlConversationRepository
from simplechat.identity.application.use_cases import AccountService
from simplechat.identity.application.use_cases.approvals import ApprovalService
from simplechat.identity.application.use_cases.factors import FactorService
from simplechat.identity.application.use_cases.recovery import RecoveryService
from simplechat.identity.application.use_cases.security import SecurityService
from simplechat.identity.application.use_cases.sessions import SessionService
from simplechat.identity.infrastructure.integrations import Argon2Passwords, InviteSecrets
from simplechat.identity.infrastructure.integrations.factors import FactorCrypto
from simplechat.identity.infrastructure.integrations.sessions import TokenSecrets
from simplechat.identity.infrastructure.persistence.approvals import SqlApprovals
from simplechat.identity.infrastructure.persistence.factors import SqlFactorStore
from simplechat.identity.infrastructure.persistence.recovery import SqlRecoveryStore
from simplechat.identity.infrastructure.persistence.repositories import SqlAccountStore
from simplechat.identity.infrastructure.persistence.security import SqlSecurityStore
from simplechat.identity.infrastructure.persistence.sessions import SqlSessionStore
from simplechat.media.application.use_cases import MediaService
from simplechat.media.infrastructure.integrations import AccessAdapter
from simplechat.media.infrastructure.persistence.repository import SqlMediaStore
from simplechat.media.infrastructure.storage import Storage
from simplechat.messaging.application.use_cases import MessagingService
from simplechat.messaging.infrastructure.integrations import (
    AttachmentAdapter,
    ConversationAdapter,
    JournalAdapter,
)
from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore
from simplechat.notifications.application.use_cases import NotificationService
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.notifications.infrastructure.persistence import SqlPushStore
from simplechat.shared.database import SqlUnitOfWork
from simplechat.shared.runtime import RandomIds, SystemClock
from simplechat.sync.application.use_cases.presence import PresenceService
from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal
from simplechat.sync.infrastructure.persistence.presence import SqlPresence


class Services:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        storage: Storage | None = None,
        apns: APNs | None = None,
    ) -> None:
        service = settings.service
        self.uow = uow = SqlUnitOfWork(session)
        ids, clock = RandomIds(), SystemClock()
        journal = (
            PostgresChangeJournal(session) if service == "all" else ServiceJournal(session, service)
        )
        if service in {"notifications", "all"}:
            push = (
                notifications.store(session, settings.push_key)
                if service == "notifications"
                else SqlPushStore(session, settings.refresh_key)
            )
            self.notifications = NotificationService(uow, push, enabled=apns is not None)
        if service in {"identity", "all"}:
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
        if service not in {"chat", "all"}:
            return

        directory = Directory(session) if service == "chat" else None
        profiles = directory or self.accounts
        prepare = directory.prepare if directory else None
        messages = SqlMessageStore(session)
        self.conversations = ConversationService(
            uow,
            SqlConversationRepository(session),
            ProfileAdapter(profiles),
            PreviewAdapter(messages),
            PersonalChangesAdapter(journal),
            clock,
            ids,
            system=SecurityPreviewAdapter(RemoteSecurity() if directory else self.security),
            prepare_profiles=prepare,
        )
        self.media = MediaService(
            uow,
            SqlMediaStore(session),
            storage,
            AccessAdapter(self.conversations, journal),
            clock,
            ids,
        )
        self.conversations.media = self.media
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
            prepare_profiles=prepare,
        )
        self.messaging = MessagingService(
            uow,
            ConversationAdapter(self.conversations, profiles),
            messages,
            JournalAdapter(journal),
            clock,
            ids,
            AttachmentAdapter(self.media),
        )
        if service == "all":
            self.presence = PresenceService(
                uow, SqlPresence(session), self.conversations, journal, clock
            )
