"""Small, validated presentation metadata for ordinary chat attachments.

These flags change presentation only. Media remains on its normal public media
URL; they never grant access or use the private view-once storage contract.
"""

import re
from uuid import UUID

SPOILER_KEY = "altaminoSpoiler"
ALBUM_KEY = "altaminoAlbum"
MAX_ALBUM_SIZE = 10

# --- extensions allow list -------------------------------------------------
#
# A message's extensions are stored and sent on to every member of the chat, so
# a client must not be able to put arbitrary service fields into them
# (replyMessage, mentionedArray, tippingCoins, linkSnippetList, ...).
#
# Fill this in with the keys the server is willing to keep. Every key that is
# not listed is dropped when a message is stored.
#
# Keys the server itself produces or reads today:
#   altaminoSpoiler, altaminoAlbum, replyMessageId, altaminoPersona,
#   linkSnippetList, mentionedArray
#
# TODO(owner): set the list, then flip ALLOWED_EXTENSION_KEYS to a set.
ALLOWED_EXTENSION_KEYS: set[str] | None = None


def filter_extensions(value, message_type, media_type):
    """Drop the extension keys the server does not accept.

    ALLOWED_EXTENSION_KEYS is still unset, so nothing is dropped yet. Once the
    allow list is filled in, every unknown key is removed here and the same
    function is used on the way out, so a stored message can never carry a
    field the server does not know about.
    """
    if ALLOWED_EXTENSION_KEYS is None:
        return dict(value) if isinstance(value, dict) else {}
    return {k: v for k, v in value.items() if k in ALLOWED_EXTENSION_KEYS}


def preview_content(value):
    """Keep native message text untouched, but hide marked spans in previews."""
    return (
        re.sub(r"\|\|[\s\S]*?\|\|", "[Spoiler]", value)
        if isinstance(value, str)
        else value
    )


def ordinary_attachment(message_type, media_type):
    return (
        type(message_type) is int
        and type(media_type) is int
        and (
            (message_type == 0 and media_type == 100)
            or (message_type == 4 and media_type in (102, 123))
        )
    )


def album_value(value):
    if not isinstance(value, dict) or set(value) != {"id", "index", "size"}:
        raise ValueError("Invalid album metadata")
    identifier, index, size = value["id"], value["index"], value["size"]
    if (
        not isinstance(identifier, str)
        or len(identifier) != 36
        or str(UUID(identifier)) != identifier
        or type(index) is not int
        or type(size) is not int
        or size < 2
        or size > MAX_ALBUM_SIZE
        or index < 0
        or index >= size
    ):
        raise ValueError("Invalid album metadata")
    return {"id": identifier, "index": index, "size": size}


def validate_extensions(value, message_type, media_type):
    if value is None:
        value = {}
    if not isinstance(value, dict) or "viewOnce" in value:
        raise ValueError("Invalid ordinary message extensions")
    result = filter_extensions(value, message_type, media_type)
    attachment = ordinary_attachment(message_type, media_type)
    if SPOILER_KEY in result:
        flag = result.pop(SPOILER_KEY)
        if type(flag) is not bool or (flag and not attachment):
            raise ValueError("Spoilers require a photo or video")
        if flag:
            result[SPOILER_KEY] = True
    if ALBUM_KEY in result:
        if not attachment:
            raise ValueError("Albums require a photo or video")
        result[ALBUM_KEY] = album_value(result[ALBUM_KEY])
    return result


def public_extensions(value, message_type, media_type):
    """Never expose malformed legacy/spoofed values as a presentation flag."""
    result = filter_extensions(value, message_type, media_type)
    spoiler = result.pop(SPOILER_KEY, None)
    album = result.pop(ALBUM_KEY, None)
    if ordinary_attachment(message_type, media_type) and "viewOnce" not in result:
        if spoiler is True:
            result[SPOILER_KEY] = True
        if album is not None:
            try:
                result[ALBUM_KEY] = album_value(album)
            except (ValueError, TypeError, AttributeError):
                pass
    return result
