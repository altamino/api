"""Account lookup by mailbox identity (see ``EmailProcessor.Canonical``).

New accounts store ``emailKey`` (the canonical mailbox). The fallback regex still
finds legacy rows, including Gmail dot/plus variants, before the backfill
migration (``scripts/migrations/backfill_email_keys.py``) has run.
"""

from helpers.processors.email import EmailProcessor


def email_filter(email) -> dict:
    """Mongo filter matching every row that owns this mailbox.

    ``emailKey`` covers accounts written since the field existed; the regex also
    catches legacy rows (including Gmail dot/plus variants) before the backfill
    migration has run.
    """
    return {
        "$or": [
            {"emailKey": EmailProcessor.Canonical(email)},
            {
                "email": {
                    "$regex": EmailProcessor.CanonicalRegex(email),
                    "$options": "i",
                }
            },
        ]
    }


async def find_users_by_email(users, email) -> list:
    """Distinct accounts owning this mailbox (at most two, natural order).

    Callers treat more than one result as an ambiguity and refuse to guess.
    """
    rows = await users.find(email_filter(email)).to_list(2)
    seen: set = set()
    result: list = []
    for row in rows:
        uid = row.get("id")
        if uid in seen:
            continue
        seen.add(uid)
        result.append(row)
    return result
