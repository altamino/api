import asyncio
import os
from io import BytesIO
from random import randint
from secrets import choice
from string import digits
from time import time
from typing import Union

# Cap what libraries are willing to decode: a small file can describe a
# gigapixel canvas and take gigabytes of RAM. Set before importing cv2.
os.environ.setdefault("OPENCV_IO_MAX_IMAGE_PIXELS", "40000000")

import cv2
import numpy as np
from numpy.random import randint as randmanyints
from PIL import Image, ImageDraw, ImageFont

# Same ceiling for PIL, which is used to read the header before decoding.
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_SIDE = 10_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


class ImageTools:
    """
    TODO:
    - rewrite this crap
    - ImageTools -> CaptchaProcessor and JPEGProcessor
        (image compress processor + converting non-gifs to jpeg processors)
    """

    @staticmethod
    def image_size_ok(image_bytes: Union[str, bytes]) -> bool:
        """Read only the header and reject absurd dimensions before decoding."""
        try:
            with Image.open(BytesIO(image_bytes)) as probe:
                width, height = probe.size
        except Exception:
            return False
        return (
            0 < width <= MAX_IMAGE_SIDE
            and 0 < height <= MAX_IMAGE_SIDE
            and width * height <= MAX_IMAGE_PIXELS
        )

    @staticmethod
    def compress(
        image_bytes: Union[str, bytes],
        image_type: Union[str, None] = None,
        max_size: int = 1024,
    ):
        # cv2.imdecode allocates width*height*3 bytes; refuse a bomb first.
        if not ImageTools.image_size_ok(image_bytes):
            raise ValueError("Image dimensions are too large")
        img = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
        if not image_type:
            if img.shape[2] == 3:
                image_type = "jpg"
            elif img.shape[2] == 4:
                image_type = "png"
            else:
                raise ValueError("Unknown image type")

        if image_type in ["jpg", "jpeg"]:
            encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), 30]
        elif image_type == "png":
            encode_params = [int(cv2.IMWRITE_PNG_COMPRESSION), 7]
        elif image_type == "webp":
            encode_params = [int(cv2.IMWRITE_WEBP_QUALITY), 30]
        elif image_type == "gif":
            return image_bytes
        else:
            raise ValueError("Unsupported image type")

        max_side = max(img.shape[:2])
        if max_side > max_size:
            scale_factor = max_size / max_side
            new_size = (
                int(img.shape[1] * scale_factor),
                int(img.shape[0] * scale_factor),
            )
            img = cv2.resize(img, new_size, interpolation=cv2.INTER_LINEAR)

        _, compressed_img = cv2.imencode("." + image_type, img, encode_params)

        return compressed_img.tobytes()

    @staticmethod
    def generate_captcha(
        code: Union[str, None] = None,
        width: int = 500,
        height: int = 100,
        bg_color: tuple = None,
        text_color: tuple = None,
    ):
        t0 = time()

        code_chars = list(code) if code else [choice(digits) for _ in range(6)]
        if not bg_color:
            bg_color = (randint(0, 256), randint(0, 256), randint(0, 256))
        if not text_color:
            text_color = (255 - bg_color[0], 255 - bg_color[1], 255 - bg_color[2])

        image = Image.new("RGB", (width, height), bg_color)
        draw = ImageDraw.Draw(image)

        font = ImageFont.truetype("./files/fonts/{}.ttf".format(randint(1, 7)), 100)

        _ = randmanyints(-5, 5, size=(len(code_chars), 2))
        __ = randmanyints(70, 80, size=len(code_chars))
        ___ = randmanyints(-10, 20, size=(len(code_chars), 2))
        for i, c in enumerate(code_chars):
            x = abs(___[i][0]) + i * __[i] + abs(_[i][0])
            y = ___[i][1] + _[i][1]
            draw.text((x, y), c, font=font, fill=text_color)

        line_count = randint(20, 40)
        x = randmanyints(0, width, size=(line_count, 2))
        y = randmanyints(0, height, size=(line_count, 2))
        fill = randmanyints(0, 255, size=(line_count, 3))
        boldness = randmanyints(2, 4, size=line_count)
        for i in range(line_count):
            draw.line(
                (x[i][0], y[i][0], x[i][1], y[i][1]),
                fill=tuple(fill[i]),
                width=boldness[i],
            )

        r = BytesIO()
        image.save(r, "JPEG")
        r.seek(0)
        return r, "".join(code_chars), time() - t0


_PRESERVE_FORMATS = {
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "png": "PNG",
    "webp": "WEBP",
    "gif": "GIF",
}


def preserve_original_image(image_bytes: bytes, image_type: str) -> bytes:
    """Validate an original image and return the bytes untouched.

    Used for Plus accounts: keeps alpha, animation and metadata instead of
    re-encoding through cv2.
    """
    try:
        with Image.open(BytesIO(image_bytes)) as image:
            if image.format != _PRESERVE_FORMATS.get(image_type.lower()):
                raise ValueError("Unexpected image format")
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("Image pixel limit exceeded")
            image.verify()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Invalid image") from exc
    return image_bytes


async def image_for_upload(
    image_bytes: bytes, image_type: str, uid: str, db=None
) -> bytes:
    """Plus accounts keep the original; everyone else gets the compressed copy.

    Heavy CPU work is pushed off the event loop.
    """
    from helpers.database.mongo import Database
    from helpers.plus_switch import PLUS_FIELDS
    from helpers.profile_badges import plus_active

    own_db = db is None
    if own_db:
        db = await Database().init()
    try:
        user = await db.get(table="Users").find_one({"id": uid}, PLUS_FIELDS)
        if plus_active(user):
            return await asyncio.to_thread(
                preserve_original_image, image_bytes, image_type
            )
        return await asyncio.to_thread(ImageTools.compress, image_bytes, image_type)
    finally:
        if own_db:
            db.close()
