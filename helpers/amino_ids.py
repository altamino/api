"""@ (aminoId) for new accounts: the nickname itself when free, else the nickname plus random digits.

"Júlia Souza" -> "JuliaSouza"; taken -> "JuliaSouza4821". A nickname with no usable latin letters or
digits (emoji only, other scripts) falls back to the old random generator.
"""

import re
import unicodedata
from secrets import randbelow

from helpers.generator import Generator

MAX_LEN = 20
SUFFIX_DIGITS = 4


def base_from_nickname(nickname: str) -> str:
    ascii_name = (
        unicodedata.normalize("NFKD", str(nickname or ""))
        .encode("ascii", "ignore")
        .decode()
    )
    base = re.sub(r"[^A-Za-z0-9_]", "", ascii_name)
    return base[:MAX_LEN]


async def _taken(users, candidate: str) -> bool:
    return bool(
        await users.find_one(
            {"aminoId": {"$regex": "^" + re.escape(candidate) + "$", "$options": "i"}},
            {"_id": 1},
        )
    )


async def for_nickname(users, nickname: str) -> str:
    base = base_from_nickname(nickname)
    if len(base) >= 3 and not await _taken(users, base):
        return base
    if base:
        stem = base[: MAX_LEN - SUFFIX_DIGITS]
        for _ in range(12):
            candidate = stem + str(randbelow(10**SUFFIX_DIGITS)).zfill(SUFFIX_DIGITS)
            if not await _taken(users, candidate):
                return candidate
    for _ in range(12):
        candidate = Generator.RandomAminoID()
        if not await _taken(users, candidate):
            return candidate
    return Generator.RandomAminoID()
