"""Private bounded view-once blobs. Never use the public media bucket for these bytes."""

import base64
import binascii
import hashlib
import re
import secrets
from io import BytesIO
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument
from PIL import Image

MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_VIDEO_BYTES = 6 * 1024 * 1024
MAX_CAPTION_CHARS = 2000
METADATA_VERSION = 2
# A full-length caption can occupy four UTF-8 bytes per character, in addition
# to the bounded base64 media and the small request envelope.
MAX_JSON_BYTES = MAX_VIDEO_BYTES * 4 // 3 + MAX_CAPTION_CHARS * 4 + 8192
RETENTION_SECONDS = 48 * 60 * 60
LEASE_SECONDS = 180
COLLECTION = "PrivateViewOnce"


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def decode_metadata(data):
    """Accept scalar metadata only; embedded reply objects are never copied."""
    if not isinstance(data, dict):
        raise ValueError("Invalid view-once request")
    caption = data.get("caption")
    if caption is None:
        caption = ""
    if (
        not isinstance(caption, str)
        or len(caption) > MAX_CAPTION_CHARS
        or "\x00" in caption
    ):
        raise ValueError("Caption limit: 2000 characters")
    reply_id = data.get("replyMessageId")
    if reply_id is not None and (
        not isinstance(reply_id, str)
        or not reply_id
        or len(reply_id) > 100
        or reply_id != reply_id.strip()
        or any(ord(char) < 32 for char in reply_id)
    ):
        raise ValueError("Invalid reply message")
    return caption, reply_id


async def valid_reply(history, reply_id):
    """The caller supplies the authorized thread's table, never a client scope."""
    if reply_id is None:
        return True
    message = await history.find_one({"messageId": reply_id}, {"messageType": 1})
    kind = message.get("messageType", 0) if message else None
    return isinstance(kind, int) and not isinstance(kind, bool) and 0 <= kind < 100


def decode_media(data):
    """Return bytes/MIME/video only after bounded strict decoding and format sniffing."""
    encoded = data.get("data")
    if not isinstance(encoded, str) or len(encoded) > MAX_VIDEO_BYTES * 4 // 3 + 4:
        raise ValueError("View-once media exceeds the size limit")
    try:
        blob = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid media encoding") from None
    if blob.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif blob.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif len(blob) >= 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        mime = "image/webp"
    elif (
        len(blob) >= 12
        and blob[4:8] == b"ftyp"
        and blob[8:12]
        in (
            b"isom",
            b"iso2",
            b"mp41",
            b"mp42",
            b"avc1",
            b"M4V ",
            b"qt  ",
        )
    ):
        mime = "video/mp4"
    elif blob.startswith(b"\x1aE\xdf\xa3"):
        mime = "video/webm"
    else:
        raise ValueError("Use a JPEG, PNG, WebP, MP4 or WebM file")
    video = mime.startswith("video/")
    if not blob or len(blob) > (MAX_VIDEO_BYTES if video else MAX_IMAGE_BYTES):
        raise ValueError("Limit: photos 4 MB, videos 6 MB")
    if bool(data.get("video")) != video:
        raise ValueError("Media type does not match its content")
    if not video:
        try:
            with Image.open(BytesIO(blob)) as image:
                if image.width * image.height > 32_000_000:
                    raise ValueError("Image dimensions exceed the limit")
                image.verify()
        except Exception:
            raise ValueError("Invalid image") from None
    return blob, mime, video


def session_fingerprint(request):
    # The token itself is never persisted in a view-once record or returned in a URL.
    return hashlib.sha256(request.headers.get("NDCAUTH", "").encode()).hexdigest()


async def indexes(table):
    # TTL removes bytes and metadata together: they are in this one private Mongo document.
    await table.create_index("expiresAt", expireAfterSeconds=0)
    await table.create_index(
        [("ndcId", 1), ("sender", 1), ("threadId", 1), ("clientRefId", 1)], unique=True
    )


async def expire(table):
    # Enforce access expiry in every query as well; Mongo's TTL monitor is asynchronous.
    await table.delete_many({"expiresAt": {"$lte": now()}})


def public_state(row, uid):
    return {
        "viewOnceId": row["_id"],
        "video": row["video"],
        "metadataVersion": METADATA_VERSION,
        "maxCaptionLength": MAX_CAPTION_CHARS,
        "opened": uid in row.get("openedBy", []),
        "expired": expired(row),
        "canPreview": uid == row["sender"]
        and not row.get("openedBy")
        and not expired(row),
        "viewCount": len(row.get("openedBy", [])) if uid == row["sender"] else 0,
        "sender": uid == row["sender"],
    }


def active_query():
    # Missing expiry means unopened/pending; legacy dated records keep their TTL.
    return {"$or": [{"expiresAt": {"$exists": False}}, {"expiresAt": {"$gt": now()}}]}


def expired(row):
    expiry = row.get("expiresAt")
    return expiry is not None and expiry <= now()


async def sender_preview(table, identifier, uid):
    # Authorization is checked by the route. No recipient claim or receipt is written.
    return await table.find_one(
        dict(
            active_query(),
            _id=identifier,
            sender=uid,
            openedBy={"$size": 0},
            ready=True,
        )
    )


async def claim(table, identifier, uid, session_hash):
    """A single compare-and-update wins across workers/devices; no read/then-write race."""
    token = secrets.token_urlsafe(32)
    lease = {
        "uid": uid,
        "session": session_hash,
        "tokenHash": hashlib.sha256(token.encode()).hexdigest(),
        "expiresAt": now() + timedelta(seconds=LEASE_SECONDS),
    }
    row = await table.find_one_and_update(
        dict(
            active_query(),
            _id=identifier,
            recipients=uid,
            sender={"$ne": uid},
            openedBy={"$ne": uid},
            ready=True,
        ),
        {"$addToSet": {"openedBy": uid}, "$set": {"leases." + uid: lease}},
        return_document=ReturnDocument.AFTER,
    )
    if (
        row
        and "expiresAt" not in row
        and set(row["recipients"]).issubset(row.get("openedBy", []))
    ):
        # Keep bytes briefly for existing video leases, then Mongo TTL deletes them.
        await table.update_one(
            {
                "_id": identifier,
                "expiresAt": {"$exists": False},
                "$expr": {"$setIsSubset": ["$recipients", "$openedBy"]},
            },
            {"$set": {"expiresAt": now() + timedelta(seconds=LEASE_SECONDS)}},
        )
    return row, token


def valid_lease(row, uid, session_hash, token):
    lease = row.get("leases", {}).get(uid, {})
    return (
        isinstance(token, str)
        and len(token) <= 128
        and lease.get("uid") == uid
        and lease.get("session") == session_hash
        and lease.get("expiresAt", datetime.min) > now()
        and secrets.compare_digest(
            lease.get("tokenHash", ""), hashlib.sha256(token.encode()).hexdigest()
        )
    )


def byte_range(header, size):
    if not header:
        return 0, size - 1, False
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not match or not any(match.groups()):
        raise ValueError("Invalid range")
    first, last = match.groups()
    if not first:
        count = int(last)
        if count <= 0:
            raise ValueError("Invalid range")
        start, end = max(0, size - count), size - 1
    else:
        start, end = int(first), min(int(last) if last else size - 1, size - 1)
    if start < 0 or start >= size or end < start:
        raise ValueError("Range outside file")
    return start, end, True
