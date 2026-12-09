import asyncio
import logging
import math
from base64 import b64decode, b64encode
from functools import wraps
from io import BytesIO
from typing import Literal

from httpx import AsyncClient, HTTPStatusError, Timeout, TransportError
from PIL import Image

from helpers.config import Config
from helpers.functions import detect_file_ext
from objects.errors import Errors


def shrink_image_data_if_needed(
    image_data: str | bytes, max_size: int = 750
) -> str | bytes:
    image_bytes = None

    if isinstance(image_data, bytes):
        image_bytes = image_data
    elif isinstance(image_data, str):
        try:
            image_bytes = b64decode(image_data)
        except Exception:
            return image_data

    if not image_bytes:
        return image_data

    try:
        with Image.open(BytesIO(image_bytes)) as img:
            width, height = img.size
            if width > max_size or height > max_size:
                ratio = max_size / max(width, height)
                new_width = int(width * ratio)
                new_height = int(height * ratio)

                resample_filter = getattr(Image, "Resampling", Image).LANCZOS
                img_format = img.format if img.format else "JPEG"
                if img_format == "GIF":
                    img_format = "JPEG"

                resized_img = img.resize(
                    (new_width, new_height), resample=resample_filter
                )
                if img_format == "JPEG" and resized_img.mode in ("RGBA", "LA", "P"):
                    resized_img = resized_img.convert("RGB")

                out_buffer = BytesIO()
                resized_img.save(out_buffer, format=img_format)
                resized_bytes = out_buffer.getvalue()

                image_bytes = resized_bytes
    except Exception as e:
        print(f"Error shrinking image: {e}")
        return image_data

    return b64encode(image_bytes).decode()


class ModerationUnavailable(Exception):
    """A valid media moderation verdict could not be obtained."""


def _validated_nsfw_score(answer):
    if not isinstance(answer, list):
        raise ValueError("Invalid moderation response")
    for entry in answer:
        if isinstance(entry, dict) and entry.get("label") == "nsfw":
            score = entry.get("score")
            if (
                type(score) not in (int, float)
                or not math.isfinite(score)
                or not 0 <= score <= 1
            ):
                raise ValueError("Invalid moderation score")
            return float(score)
    raise ValueError("Missing moderation verdict")


async def bbnonsfw_manual_check(image: str | bytes) -> bool:
    """Verdict only from a valid scanner response, with bounded retry."""
    if not Config.ENABLE_BBNONSFW:
        return False
    if isinstance(image, bytes):
        first_bytes = image[:128]
    elif isinstance(image, str):
        first_bytes = b64decode(image)[:128]
    else:
        raise ValueError("Empty image data")
    if detect_file_ext(first_bytes) is None:
        return False
    image = await asyncio.to_thread(shrink_image_data_if_needed, image, 650)
    if isinstance(image, bytes):
        image = b64encode(image).decode()
    timeout = Timeout(15.0, connect=3.0, write=10.0, pool=3.0)
    reason = "unavailable"
    async with AsyncClient(timeout=timeout) as client:
        for attempt in range(2):
            try:
                response = await client.post(
                    Config.BBNONSFW_API_URL,
                    json={"i": image},
                    headers={"Authorization": f"Bearer {Config.BBNONSFW_API_KEY}"},
                )
                response.raise_for_status()
                score = _validated_nsfw_score(response.json())
                return score > 0.87
            except TransportError as error:
                reason = type(error).__name__
            except HTTPStatusError as error:
                status = error.response.status_code
                reason = "upstream_http_" + str(status)
                if status not in (408, 425, 429, 500, 502, 503, 504):
                    break
            except ValueError:
                reason = "invalid_response"
            if attempt == 0:
                await asyncio.sleep(0.2)
    # never log the image, request, credentials or response body
    logging.getLogger("altamino").warning("Image analysis unavailable (%s)", reason)
    raise ModerationUnavailable(reason)


def bbnonsfw(
    target: Literal["body", "json"],
    key: str | None = None,
    body_limit=None,
):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            if not Config.ENABLE_BBNONSFW:
                return await func(*args, **kwargs)
            request = kwargs.get("request")
            if target == "body":
                body = await request.body()
                # check size first, before base64 and the external call
                limit = (
                    body_limit(request, body, kwargs.get("target", ""))
                    if body_limit is not None
                    else Config.MAX_FILE_SIZE
                )
                if len(body) > limit:
                    logging.getLogger("altamino").info(
                        "Media upload rejected: size limit"
                    )
                    return Errors.BigMediaContent()
                if await bbnonsfw_manual_check(body):
                    logging.getLogger("altamino").info(
                        "Media upload rejected: moderation verdict"
                    )
                    return Errors.NSFWContent()
            return await func(*args, **kwargs)

        return wrapper

    return decorator
