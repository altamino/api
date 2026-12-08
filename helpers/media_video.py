"""Video uploads through /media/upload (story scenes, post videos): the app sends video.mp4 + cover.jpg as multipart.

Parsed in RAM with the same bounds and MP4/cover checks as native chat videos; no temporary files.
"""

from email import policy
from email.parser import BytesParser
import re
import hashlib

from helpers.chat_video import MAX_COVER_BYTES, MAX_VIDEO_BYTES
from datetime import datetime, timezone

MAX_UPLOAD_BYTES = MAX_VIDEO_BYTES + MAX_COVER_BYTES + 16384
UPLOAD_PATH = re.compile(
    r"(?:/api/v1)?/(?:g|x\d+)/s/media/upload(?:/target/[a-z0-9-]{1,40})?\Z"
)


def is_video_upload(request):
    return (
        request.method == "POST"
        and UPLOAD_PATH.fullmatch(request.url.path)
        and request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        == "multipart/form-data"
    )


def declared_size_ok(request):
    length = request.headers.get("content-length", "")
    return not length or (length.isdigit() and 0 < int(length) <= MAX_UPLOAD_BYTES)


async def parts(request):
    """-> (video bytes, cover bytes | None). The video is the part holding an MP4, the cover the one holding an image."""
    content_type = request.headers.get("content-type", "")
    if "\r" in content_type or "\n" in content_type or len(content_type) > 256:
        raise ValueError("content type")
    raw = await request.body()
    if not raw or len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError("size")
    envelope = BytesParser(policy=policy.default).parsebytes(
        ("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode(
            "ascii"
        )
        + raw
    )
    if not envelope.is_multipart() or envelope.defects:
        raise ValueError("multipart")
    video = cover = None
    for count, part in enumerate(envelope.iter_parts()):
        if (
            count >= 2
            or part.is_multipart()
            or part.defects
            or part.get_content_disposition() != "form-data"
        ):
            raise ValueError("multipart parts")
        if part.get("content-transfer-encoding", "binary").lower() not in (
            "binary",
            "8bit",
            "7bit",
        ):
            raise ValueError("encoding")
        value = part.get_payload(decode=True)
        if not isinstance(value, bytes) or not value:
            raise ValueError("part bytes")
        if value[4:8] == b"ftyp":
            if video is not None:
                raise ValueError("two videos")
            video = value
        else:
            if cover is not None:
                raise ValueError("two covers")
            cover = value
    if (
        video is None
        or len(video) > MAX_VIDEO_BYTES
        or (cover is not None and len(cover) > MAX_COVER_BYTES)
    ):
        raise ValueError("video/cover limit")
    return video, cover


async def remember(db, uid, url, details):
    """A server-created receipt permits the native upload-then-message flow without trusting URLs/metadata."""
    await db.get(table="VideoUploads").update_one(
        {"_id": hashlib.sha256(url.encode()).hexdigest(), "uid": uid},
        {
            "$setOnInsert": {
                "url": url,
                "uid": uid,
                "details": details,
                "createdAt": datetime.now(timezone.utc),
            }
        },
        upsert=True,
    )


async def uploaded(db, uid, url):
    if not isinstance(url, str) or len(url) > 2048:
        return None
    row = await db.get(table="VideoUploads").find_one(
        {"_id": hashlib.sha256(url.encode()).hexdigest(), "uid": uid}
    )
    return dict(row["details"]) if row else None
