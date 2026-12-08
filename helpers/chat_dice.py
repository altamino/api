"""Server-generated chat dice. Input never supplies the result or attribution."""

import re
import secrets


def command(data):
    if (
        type(data.get("type")) is not int
        or data["type"] != 0
        or data.get("mediaType", 0) != 0
        or data.get("mediaUploadValue")
        or data.get("mediaValue")
        or data.get("stickerId")
    ):
        return None
    text = data.get("content")
    if not isinstance(text, str):
        return None
    text = text.strip().lower()
    if text in ("/moeda", "/coin"):
        return 0
    if text in ("/dado", "/dice", "/roll"):
        return 6
    match = re.fullmatch(r"/(?:dado\s+|dice\s+|roll\s+d?|d)([0-9]{1,10})", text)
    if not match:
        return None
    sides = int(match[1])
    return sides if 1 <= sides <= 1000000000 else None


def result_message(sides, nickname, lang, randbelow=secrets.randbelow):
    if type(sides) is not int or not 0 <= sides <= 1000000000:
        raise ValueError("unsupported dice")
    value = randbelow(2 if sides == 0 else sides) + 1
    # Results are plain text. Keep nickname to a single readable line.
    name = " ".join(str(nickname or "User").split())[:100]
    lang = str(lang).lower().split("-")[0].split("_")[0]
    if sides == 0:
        word = (
            {
                "pt": ("cara", "coroa"),
                "es": ("cara", "cruz"),
                "fr": ("face", "pile"),
            }.get(lang, ("heads", "tails"))
        )[value - 1]
        verb = {
            "pt": "jogou uma moeda",
            "es": "lanzó una moneda",
            "fr": "a lancé une pièce",
        }.get(lang, "flipped a coin")
        return f"🪙 {name} {verb}: {word}"
    verb = {"pt": "rolou um", "es": "tiró un", "fr": "a lancé un"}.get(lang, "rolled a")
    return f"🎲 {name} {verb} d{sides}: {value}"
