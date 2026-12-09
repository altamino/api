"""Chat access: public threads read by any signed-in account, closed ones by members/invitees; writes need membership."""

from objects.types import ChatType

# closed chat types
CLOSED_TYPES = (ChatType.Private, ChatType.PrivateGroup)
# readable but not writable/joinable states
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
    """May post? Membership is required."""
    if not uid or is_banned(chat, uid):
        return False
    if is_inactive(chat):
        return False
    return is_member(chat, uid)


def can_join(chat: dict, uid: str | None) -> bool:
    """May join? Open needs nothing; closed needs an invite."""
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
    """May invite? Only members, never into private (2-person) chats."""
    if not uid or is_banned(chat, uid):
        return False
    if chat_type(chat) == ChatType.Private:
        return False
    if not is_member(chat, uid):
        return False
    if is_staff(chat, uid):
        return True
    return bool(chat.get("canMembersInvite", True))


def access_fields(uid: str | None = None) -> dict:
    """Projection for access checks; membership arrays hold at most the caller."""
    fields = {
        "_id": 0,
        "status": 1,
        "chatType": 1,
        "fansOnly": 1,
        "hostId": 1,
        "cohostsIds": 1,
    }
    if uid:
        caller = {"$elemMatch": {"$eq": uid}}
        fields["memberList"] = caller
        fields["invitedList"] = caller
        fields["bannedUids"] = caller
    else:
        fields["memberList"] = 1
        fields["invitedList"] = 1
        fields["bannedUids"] = 1
    return fields
