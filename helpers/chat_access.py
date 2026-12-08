"""One access rule for chat threads.

Public chats (chatType 2) are readable by any signed-in account. Private and
private-group chats (0 and 1) are readable only by the members and by the
accounts that were invited to them. Writing always needs membership, an invite
is not enough: an invitee has to join first.

Every chat handler asks this module instead of re-deriving the rule from
memberList/invitedList/chatType on its own.
"""

from objects.types import ChatType

# Chat types that are not open to everybody.
CLOSED_TYPES = (ChatType.Private, ChatType.PrivateGroup)
# A chat in one of these states may still be read, but not written to or joined.
INACTIVE_STATUSES = (5, 9, 10)


def is_inactive(chat: dict) -> bool:
    return chat.get("status", 0) not in (0, None)


def chat_type(chat: dict) -> int:
    value = chat.get("chatType")
    return value if type(value) is int else ChatType.Private


def is_member(chat: dict, uid: str | None) -> bool:
    return bool(uid) and uid in (chat.get("memberList") or [])


def is_invited(chat: dict, uid: str | None) -> bool:
    return bool(uid) and uid in (chat.get("invitedList") or [])


def is_banned(chat: dict, uid: str | None) -> bool:
    return bool(uid) and uid in (chat.get("bannedUids") or [])


def is_host(chat: dict, uid: str | None) -> bool:
    return bool(uid) and uid == chat.get("hostId")


def is_cohost(chat: dict, uid: str | None) -> bool:
    return bool(uid) and uid in (chat.get("cohostsIds") or [])


def is_staff(chat: dict, uid: str | None) -> bool:
    """Host or co-host of this chat."""
    return is_host(chat, uid) or is_cohost(chat, uid)


def can_read(chat: dict, uid: str | None) -> bool:
    """May the account see the chat and its history?"""
    if not uid or is_banned(chat, uid):
        return False
    if chat_type(chat) == ChatType.Public:
        return True
    return is_member(chat, uid) or is_invited(chat, uid)


def can_write(chat: dict, uid: str | None) -> bool:
    """May the account post into the chat? Membership is required."""
    if not uid or is_banned(chat, uid):
        return False
    if is_inactive(chat):
        return False
    return is_member(chat, uid)


def can_join(chat: dict, uid: str | None) -> bool:
    """May the account join the chat?

    Open chats need nothing, closed chats need an invitation.
    """
    if not uid or is_banned(chat, uid):
        return False
    if is_member(chat, uid):
        return True
    if is_inactive(chat):
        return False
    if chat_type(chat) == ChatType.Public:
        return True
    return is_invited(chat, uid)


def may_invite(chat: dict, uid: str | None) -> bool:
    """May the account invite somebody else into the chat?

    Only members may invite, and only into chats that accept invitations:
    private chats are made for two people, so nobody is invited into them.
    """
    if not uid or is_banned(chat, uid):
        return False
    if chat_type(chat) == ChatType.Private:
        return False
    if not is_member(chat, uid):
        return False
    if is_staff(chat, uid):
        return True
    return bool(chat.get("canMembersInvite", True))
