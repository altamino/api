"""Bounded native chat-video multipart, parsed in RAM without temporary files."""

from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from io import BytesIO
import json
import re
import struct

from PIL import Image

MAX_VIDEO_BYTES = 20 * 1024 * 1024
MAX_COVER_BYTES = 2 * 1024 * 1024
MAX_PAYLOAD_BYTES = 32768
MAX_MULTIPART_BYTES = MAX_VIDEO_BYTES + MAX_COVER_BYTES + MAX_PAYLOAD_BYTES + 16384
MESSAGE_PATH = re.compile(
    r"(?:/api/v1)?/(?:g|x\d+)/s/chat/thread/[^/]{1,100}/message\Z"
)


@dataclass(frozen=True)
class MultipartVideo:
    data: dict
    signature_body: bytes
    video: bytes
    cover: bytes | None


def is_chat_upload(request):
    return (
        request.method == "POST"
        and MESSAGE_PATH.fullmatch(request.url.path)
        and request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        == "multipart/form-data"
    )


async def multipart_video(request):
    cached = getattr(request.state, "chat_multipart_video", None)
    if cached is not None:
        return cached
    if not is_chat_upload(request):
        raise ValueError("Not a native chat video upload")
    content_type = request.headers.get("content-type", "")
    if "\r" in content_type or "\n" in content_type or len(content_type) > 256:
        raise ValueError("Invalid multipart content type")
    raw = await request.body()
    if not raw or len(raw) > MAX_MULTIPART_BYTES:
        raise ValueError("Video limit: 20 MB; cover limit: 2 MB")
    envelope = BytesParser(policy=policy.default).parsebytes(
        ("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode(
            "ascii"
        )
        + raw
    )
    if not envelope.is_multipart() or envelope.defects:
        raise ValueError("Invalid multipart body")
    parts = {}
    for part in envelope.iter_parts():
        if part.is_multipart() or part.defects or len(parts) >= 3:
            raise ValueError("Invalid multipart parts")
        if part.get_content_disposition() != "form-data":
            raise ValueError("Invalid multipart disposition")
        name = part.get_param("name", header="content-disposition")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name)
            or name in parts
        ):
            raise ValueError("Invalid or repeated multipart name")
        if part.get("content-transfer-encoding", "binary").lower() not in (
            "binary",
            "8bit",
            "7bit",
        ):
            raise ValueError("Unsupported multipart encoding")
        value = part.get_payload(decode=True)
        if not isinstance(value, bytes):
            raise ValueError("Invalid multipart bytes")
        parts[name] = value
    payload = parts.pop("payload", None)
    if not payload or len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError("Invalid multipart payload")
    data = json.loads(payload.decode("utf-8"))
    if (
        not isinstance(data, dict)
        or type(data.get("type")) is not int
        or type(data.get("mediaType")) is not int
        or data.get("type") != 4
        or data.get("mediaType") not in (102, 123)
    ):
        raise ValueError("Multipart is reserved for native video messages")
    upload = data.get("videoUpload")
    if (
        not isinstance(upload, dict)
        or set(upload) != {"contentType", "video", "cover"}
        or upload.get("contentType") != "video/mp4"
    ):
        raise ValueError("Invalid video upload description")
    video_name, cover_name = upload["video"], upload["cover"]
    if (
        not isinstance(video_name, str)
        or not isinstance(cover_name, str)
        or video_name == cover_name
        or video_name == "payload"
        or cover_name == "payload"
    ):
        raise ValueError("Invalid media part names")
    video, cover = parts.pop(video_name, None), parts.pop(cover_name, None)
    if (
        parts
        or not video
        or len(video) > MAX_VIDEO_BYTES
        or (cover is not None and len(cover) > MAX_COVER_BYTES)
    ):
        raise ValueError("Invalid media parts or video/cover exceeds limit")
    result = MultipartVideo(data, payload, video, cover)
    request.state.chat_multipart_video = result
    return result


def _boxes(blob, start, end):
    cursor = start
    count = 0
    while cursor < end:
        count += 1
        if count > 2048:
            raise ValueError("Too many MP4 boxes")
        if end - cursor < 8:
            raise ValueError("Truncated MP4 box")
        size, kind = struct.unpack_from(">I4s", blob, cursor)
        header = 8
        if size == 1:
            if end - cursor < 16:
                raise ValueError("Truncated extended MP4 box")
            size = struct.unpack_from(">Q", blob, cursor + 8)[0]
            header = 16
        elif size == 0:
            size = end - cursor
        if size < header or cursor + size > end:
            raise ValueError("Invalid MP4 box bounds")
        yield kind, cursor + header, cursor + size
        cursor += size


def video_info(blob):
    """Validate MP4 structure and an actual video track; derive duration/dimensions.

    The normal media CDN serves the original validated bytes. This is not a
    transcoder or an assertion that every device supports every MP4 codec.
    """
    if not isinstance(blob, bytes) or not blob or len(blob) > MAX_VIDEO_BYTES:
        raise ValueError("Video exceeds the limit")
    top = list(_boxes(blob, 0, len(blob)))
    ftyp = next(((a, b) for k, a, b in top if k == b"ftyp"), None)
    moov = next(((a, b) for k, a, b in top if k == b"moov"), None)
    if (
        not ftyp
        or ftyp[1] - ftyp[0] < 8
        or not moov
        or not any(k == b"mdat" and b - a > 16 for k, a, b in top)
    ):
        raise ValueError("Use a complete MP4 video")
    for kind, start, end in _boxes(blob, *moov):
        if kind != b"trak":
            continue
        mdia = next(
            ((a, b) for k, a, b in _boxes(blob, start, end) if k == b"mdia"), None
        )
        if not mdia:
            continue
        media = list(_boxes(blob, *mdia))
        handler = next(((a, b) for k, a, b in media if k == b"hdlr"), None)
        if (
            not handler
            or handler[1] - handler[0] < 12
            or blob[handler[0] + 8 : handler[0] + 12] != b"vide"
        ):
            continue
        mdhd = next(((a, b) for k, a, b in media if k == b"mdhd"), None)
        minf = next(((a, b) for k, a, b in media if k == b"minf"), None)
        if not mdhd or not minf:
            raise ValueError("Missing MP4 video metadata")
        header, finish = mdhd
        if blob[header] == 0 and finish - header >= 20:
            timescale, duration = struct.unpack_from(">II", blob, header + 12)
        elif blob[header] == 1 and finish - header >= 32:
            timescale = struct.unpack_from(">I", blob, header + 20)[0]
            duration = struct.unpack_from(">Q", blob, header + 24)[0]
        else:
            raise ValueError("Invalid MP4 timing")
        seconds = duration / timescale if timescale else 0
        if not 0 < seconds <= 3600:
            raise ValueError("Video must have a valid duration up to one hour")
        stbl = next(((a, b) for k, a, b in _boxes(blob, *minf) if k == b"stbl"), None)
        stsd = (
            next(((a, b) for k, a, b in _boxes(blob, *stbl) if k == b"stsd"), None)
            if stbl
            else None
        )
        if not stsd or stsd[1] - stsd[0] < 8:
            raise ValueError("Missing MP4 sample descriptions")
        for codec, sample, sample_end in _boxes(blob, stsd[0] + 8, stsd[1]):
            if (
                codec
                not in (b"avc1", b"avc3", b"hvc1", b"hev1", b"mp4v", b"vp09", b"av01")
                or sample_end - sample < 78
            ):
                continue
            width, height = struct.unpack_from(">HH", blob, sample + 24)
            if (
                not 0 < width <= 8192
                or not 0 < height <= 8192
                or width * height > 32_000_000
            ):
                raise ValueError("Invalid video dimensions")
            return {
                "duration": max(1, round(seconds)),
                "width": width,
                "height": height,
            }
    raise ValueError("The MP4 has no supported video track")


def cover_image(blob):
    if blob is None:
        return None
    if not blob or len(blob) > MAX_COVER_BYTES:
        raise ValueError("Invalid video cover size")
    try:
        with Image.open(BytesIO(blob)) as image:
            if (
                image.width * image.height > 32_000_000
                or image.width > 8192
                or image.height > 8192
            ):
                raise ValueError("Video cover dimensions exceed the limit")
            image.verify()
        with Image.open(BytesIO(blob)) as image:
            image = image.convert("RGB")
            image.thumbnail((1280, 1280))
            out = BytesIO()
            image.save(out, "JPEG", quality=88)
            return out.getvalue()
    except Exception:
        raise ValueError("Invalid video cover") from None
