"""Android 9 profile media compatibility. Original objects are never overwritten."""

import asyncio
import hashlib
import logging
import re
from io import BytesIO
from urllib.parse import urlsplit

from boto3 import client
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
from PIL import Image
from helpers.config import Config

log = logging.getLogger(__name__)
MAX_BYTES = 8 * 1024 * 1024
MAX_FRAME_PIXELS = 1024 * 1024
MAX_TOTAL_PIXELS = 24 * 1024 * 1024
MAX_FRAMES = 120
LIMIT = asyncio.Semaphore(2)
PREFIX = "compat/android9/profile-v1/"


def affected(ua):
    return bool(re.match(r"Dalvik/\S+ \(Linux; U; Android 9(?:\.\d+)*;", ua or ""))


def source_key(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc not in (
        "media.altamino.top",
        "static.altamino.top",
    ):
        return None
    # Only immutable first-party image uploads; never follow an arbitrary URL.
    key = url.path.lstrip("/")
    if not key.startswith(Config.S3_IMAGES_FOLDER):
        return None
    name = key[len(Config.S3_IMAGES_FOLDER) :]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}\.gif", name, re.I):
        return None
    return key


def encode_gif(data):
    with Image.open(BytesIO(data)) as im:
        if im.format != "GIF":
            raise ValueError("not a GIF")
        width, height = im.size
        if width * height > MAX_FRAME_PIXELS:
            raise ValueError("image exceeds safe decode size")
        count = im.n_frames
        loop = im.info.get("loop", 1)
        animated = (
            1 < count <= MAX_FRAMES and width * height * count <= MAX_TOTAL_PIXELS
        )
        frames, delays = [], []
        for i in range(count if animated else 1):
            im.seek(i)
            frames.append(im.convert("RGBA"))
            delays.append(max(20, min(60000, int(im.info.get("duration", 100) or 100))))
        out = BytesIO()
        if animated:
            frames[0].save(
                out,
                "WEBP",
                save_all=True,
                append_images=frames[1:],
                duration=delays,
                loop=loop,
                quality=80,
                method=3,
            )
        else:
            frames[0].save(out, "WEBP", lossless=True)
        result = out.getvalue()
        if len(result) > MAX_BYTES:
            out = BytesIO()
            frames[0].save(out, "WEBP", quality=75)
            result = out.getvalue()
        return result


def variant(key):
    s3 = client(
        Config.S3_SERVICE_NAME,
        aws_access_key_id=Config.S3_ACCESS_KEY,
        aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
        endpoint_url=Config.S3_ENDPOINT_URL,
        config=BotoConfig(
            connect_timeout=2, read_timeout=5, retries={"max_attempts": 1}
        ),
    )
    bucket = Config.S3_BUCKET_NAME
    # Include source ETag so a changed object never reuses an old conversion.
    meta = s3.head_object(Bucket=bucket, Key=key)
    if not 0 < meta["ContentLength"] <= MAX_BYTES:
        return None
    digest = hashlib.sha256((key + "|" + meta.get("ETag", "")).encode()).hexdigest()
    dest = PREFIX + digest + ".webp"
    try:
        s3.head_object(Bucket=bucket, Key=dest)
        return Config.MEDIA_BASE_URL + dest
    except ClientError as exc:
        if str(exc.response.get("Error", {}).get("Code")) not in (
            "404",
            "NoSuchKey",
            "NotFound",
        ):
            raise
    obj = s3.get_object(Bucket=bucket, Key=key)
    with obj["Body"] as body:
        data = body.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        return None
    result = encode_gif(data)
    s3.put_object(
        Bucket=bucket,
        Key=dest,
        Body=result,
        ContentType="image/webp",
        CacheControl="public,max-age=86400",
    )
    return Config.MEDIA_BASE_URL + dest


async def compatible_profile(profile, ua):
    if not isinstance(profile, dict) or not affected(ua):
        return profile
    # Limit to actual profile artwork; don't touch descriptions, links, etc.
    keys = set()

    def gather(value):
        if isinstance(value, dict):
            for item in value.values():
                gather(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                gather(item)
        elif len(keys) < 4:
            key = source_key(value)
            if key:
                keys.add(key)

    fields = {
        k: profile[k] for k in ("icon", "mediaList", "avatarFrame") if k in profile
    }
    ext = profile.get("extensions")
    if isinstance(ext, dict):
        fields["style"] = ext.get("style")
    gather(fields)
    if not keys:
        return profile
    replacements = {}
    for key in keys:
        try:
            # Skip work when both workers are busy instead of queueing many requests.
            if LIMIT.locked():
                continue
            async with LIMIT:
                value = await asyncio.to_thread(variant, key)
            if value:
                replacements[key] = value
        except Exception as exc:
            log.warning(
                "Android9 profile media conversion failed: %s", type(exc).__name__
            )

    def replace(value):
        if isinstance(value, dict):
            return {k: replace(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [replace(v) for v in value]
        return replacements.get(source_key(value), value)

    result = dict(profile)
    for k in ("icon", "mediaList", "avatarFrame"):
        if k in result:
            result[k] = replace(result[k])
    if isinstance(ext, dict) and "style" in ext:
        result["extensions"] = dict(ext, style=replace(ext["style"]))
    return result
