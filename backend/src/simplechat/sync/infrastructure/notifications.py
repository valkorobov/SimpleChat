from uuid import UUID

from simplechat.sync.domain import CallChange, Change, ChatChange, PresenceChange, UserChange

CHANNEL = "simplechat_chat_changes"


def encode(change: Change) -> str:
    if isinstance(change, CallChange):
        if change.group:
            return f"room:{change.account_id}"
        return f"call:{change.account_id}"
    if isinstance(change, PresenceChange):
        return f"presence:{change.account_id}"
    if isinstance(change, UserChange):
        return f"user:{change.account_id}"
    return f"{change.chat_id}:{change.seq}"


def decode(payload: str) -> Change:
    key, _, value = payload.partition(":")
    if key == "room":
        return CallChange(UUID(value), group=True)
    if key == "call":
        return CallChange(UUID(value))
    if key == "presence":
        return PresenceChange(UUID(value))
    if key == "user":
        return UserChange(UUID(value))
    if not value.isascii() or not value.isdecimal() or value.startswith("0"):
        raise ValueError("Invalid change sequence")
    return ChatChange(UUID(key), int(value))
