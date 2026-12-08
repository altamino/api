from base64 import b85decode, b85encode
from hashlib import blake2s
from tempfile import NamedTemporaryFile
from urllib.parse import urlparse
from uuid import UUID

import mutagen
from fastapi import Request

from .config import Config
from .generator import Generator


def is_hex_str(s: str, limited_to: int | None = None) -> bool:
    if s is None or (limited_to is not None and len(s) != limited_to):
        return False
    return all(c in "0123456789abcdefABCDEF" for c in s)


def audio_length(data: bytes) -> float:
    try:
        with NamedTemporaryFile(
            mode="w+b",
            delete=True,
            prefix="audio_note-",
            suffix=".aac",
        ) as fakefile:
            fakefile.write(data)
            fakefile.seek(0)
            tag = mutagen.File(fakefile)
            return round(tag.info.length, 2)
    except Exception as e:
        print("Can't calculate audio length:", e)
        return 0


def is_app_link(url: str) -> bool:
    """
    to avoid external links
    """
    if not isinstance(url, str) or not url or len(url) > 2048:
        return False
    # Backslashes and whitespace parse differently across clients; reject them.
    if "\\" in url or any(c.isspace() for c in url):
        return False

    candidate = url if url.startswith(("http://", "https://")) else "https://" + url
    try:
        parsed = urlparse(candidate)
        port = parsed.port
    except ValueError:
        return False

    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    if port not in (None, 443):
        return False

    host = parsed.hostname
    if not host or not Config.SITE_DOMAIN:
        return False
    return host == Config.SITE_DOMAIN or host.endswith("." + Config.SITE_DOMAIN)


def detect_file_ext(data: bytes) -> str | None:
    if len(data) < 12:
        return None

    # JPEG
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpeg"
    # PNG
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    # GIF
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ".gif"
    # WebP
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"

    return None


def parse_page_token(pageToken: str | None, start: int) -> int:
    """
    start param is important since it will fallback to it when pagetoken is invalid
    """

    try:
        decoded = b85decode(pageToken).decode()
        return max(0, int(decoded) if decoded.isdigit() else 0)
    except Exception:
        return start


def calculate_page_tokens(start: int, size: int, data: list) -> dict:
    """
    data param is important since
    if there is no data or len(data) < size
    it will return empty nextPageToken
    to stop infinite loop of getting data
    """
    prevPageCalc = "0" if start - size <= 0 else str(start - size)
    nextPageCalc = str(size + start)

    return {
        "prevPageToken": str2b85(prevPageCalc),
        "nextPageToken": None if len(data) < size else str2b85(nextPageCalc),
    }


def str2b85(data: str) -> str:
    return b85encode(data.encode()).decode()


def is_valid_uuid4(uuid_str: str) -> bool:
    try:
        return UUID(uuid_str).version == 4
    except ValueError:
        return False


def get_ip(request: Request) -> str:
    """since our servers under cloudflare, we need CF-Connecting-IP instead of X-Forwarded-For"""
    return (
        request.headers.get("CF-Connecting-IP")
        or request.headers.get("X-Forwarded-For")
        or request.client.host
        or "1.1.1.1"
    )


def get_hashed_ip(request: Request) -> str:
    return make_hash(get_ip(request), salt=b"ip")


def make_hash(*args: str | bytes, salt: bytes = None, need_salt: bool = False):
    """
    pass any data that string or bytes to make hash
    salt is max 8 bytes long
    """
    to_hash = b"".join(
        [item if isinstance(item, bytes) else item.encode() for item in args]
    )
    if need_salt and not salt:
        salt = Generator.Bytes(4)

    if salt:
        return blake2s(to_hash, salt=salt).hexdigest()
    return blake2s(to_hash).hexdigest()
