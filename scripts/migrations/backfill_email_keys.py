"""Backfill ``Users.emailKey`` (the canonical mailbox) for legacy accounts.

New registrations store ``emailKey`` directly. This adds it to accounts created
before the field existed, so Gmail dot/plus and ``googlemail.com`` aliases all
resolve to the same mailbox.

A mailbox that already owns more than one account is reported and left without
``emailKey``: writing it on both rows would collide with the unique index and it
would be wrong to silently pick one. Those accounts keep working through the
regex fallback until an operator merges them.

```sh
python -m scripts.migrations.backfill_email_keys --dry-run   # plan + duplicates
python -m scripts.migrations.backfill_email_keys             # write emailKey
```
"""

import argparse
import asyncio
import json
from collections import Counter

from pymongo import UpdateOne
from pymongo.errors import BulkWriteError

from helpers.database.mongo import Database
from helpers.processors.email import EmailProcessor

BATCH = 500


async def flush(users, ops: list, report: dict, dry_run: bool) -> None:
    if not ops:
        return
    if not dry_run:
        try:
            result = await users.bulk_write(ops, ordered=False)
            report["updated"] += result.modified_count
        except BulkWriteError:
            # A concurrent registration took the key; re-running retries the rest.
            report["write_errors"] += 1
    ops.clear()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    db = await Database().init()
    report = {
        "scanned": 0,
        "updated": 0,
        "without_email": 0,
        "duplicate_mailboxes": 0,
        "skipped_duplicate_rows": 0,
        "write_errors": 0,
    }
    counts: Counter = Counter()
    try:
        users = db.get(table="Users")
        # Pass 1: how many accounts own each mailbox.
        async for row in users.find({}, {"email": 1}):
            email = row.get("email")
            if not isinstance(email, str) or not email.strip():
                continue
            counts[EmailProcessor.Canonical(email)] += 1

        # Pass 2: key only unambiguous mailboxes.
        ops: list = []
        async for row in users.find({}, {"email": 1}):
            report["scanned"] += 1
            email = row.get("email")
            if not isinstance(email, str) or not email.strip():
                report["without_email"] += 1
                continue
            key = EmailProcessor.Canonical(email)
            if counts[key] > 1:
                report["skipped_duplicate_rows"] += 1
                continue
            ops.append(UpdateOne({"_id": row["_id"]}, {"$set": {"emailKey": key}}))
            if len(ops) >= BATCH:
                await flush(users, ops, report, args.dry_run)
        await flush(users, ops, report, args.dry_run)
    finally:
        db.close()

    duplicates = {key: n for key, n in counts.items() if n > 1}
    report["duplicate_mailboxes"] = len(duplicates)
    print("RESULT", json.dumps(report), flush=True)
    if duplicates:
        print(
            "DUPLICATE_MAILBOXES",
            json.dumps(duplicates, ensure_ascii=False, sort_keys=True),
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(main())
