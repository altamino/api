"""Backfill `consecutiveDaysOfCheckIns` / `lastCheckInDate` on member rows.

The streak leaderboard reads those two fields from `x{ndc}.Users` instead of
scanning every member's whole check-in history. Rows created before that change
do not have them, so until a member checks in again they are missing from the
leaderboard. This script fills them in from the existing `checkInHistory`.

    # dry run first (writes nothing):
    python scripts/backfill_streaks.py --dry-run
    # then for real:
    MONGODB_CONNECTION_STRING=... MONGODB_MAIN_DB=... python scripts/backfill_streaks.py
    # or:
    python scripts/backfill_streaks.py --uri "mongodb://..." --db altamino

`consecutiveDaysOfCheckIns` is the streak ending on the member's last check-in
day; if that day is neither today nor yesterday (UTC) the streak is broken and
the value is set to 0. `lastCheckInDate` is that last day. The date rule matches
the running API (server UTC days, see helpers.checkins.server_today).

Safe to re-run: it only sets these two fields and never touches `checkInHistory`
or rewards.
"""

import argparse
import os
import re
from datetime import UTC, datetime, timedelta

from pymongo import MongoClient, UpdateOne
from pymongo.errors import ConfigurationError, PyMongoError

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_WALK = 10000  # safety cap on the backward streak walk
BATCH = 1000


def _load_env_file(path: str) -> None:
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _resolve(args):
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    _load_env_file(os.path.join(root, ".env"))
    _load_env_file(os.path.join(os.path.dirname(root), ".env"))

    uri = args.uri or os.environ.get("MONGODB_CONNECTION_STRING")
    dbname = args.db or os.environ.get("MONGODB_MAIN_DB")
    if not uri:
        print("Set MONGODB_CONNECTION_STRING (or --uri).")
        return None, None
    client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
    if not dbname:
        try:
            dbname = client.get_default_database().name
        except ConfigurationError:
            dbname = None
    if not dbname:
        client.close()
        print("Set MONGODB_MAIN_DB (or --db), or put the database in the URI.")
        return None, None
    return client, dbname


def _last_and_streak(history, today: str, yesterday: str):
    """-> (last_check_in_date, streak) or None if there is no usable history."""
    if not isinstance(history, dict):
        return None
    dates = [
        day
        for day, value in history.items()
        if value and isinstance(day, str) and DATE_RE.match(day)
    ]
    if not dates:
        return None
    last = max(dates)
    streak = 0
    cur = datetime.strptime(last, "%Y-%m-%d").date()
    while streak < MAX_WALK and history.get(cur.strftime("%Y-%m-%d")):
        streak += 1
        cur -= timedelta(days=1)
    if last not in (today, yesterday):
        streak = 0  # broken streak: the member is not on the board
    return last, streak


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill check-in streaks.")
    parser.add_argument("--uri", help="MongoDB connection string (overrides env)")
    parser.add_argument("--db", help="main database name (overrides env)")
    parser.add_argument("--dry-run", action="store_true", help="report only")
    parser.add_argument("--ndc", type=int, help="only this community id")
    args = parser.parse_args()

    client, dbname = _resolve(args)
    if client is None:
        return 2
    try:
        client.admin.command("ping")
    except PyMongoError as exc:
        client.close()
        print(f"Cannot reach MongoDB: {exc}")
        return 2

    now = datetime.now(UTC)
    today = now.date().strftime("%Y-%m-%d")
    yesterday = (now.date() - timedelta(days=1)).strftime("%Y-%m-%d")
    print(f"today(UTC)={today} yesterday={yesterday} dry_run={args.dry_run}")

    main_db = client[dbname]
    if args.ndc is not None:
        community_ids = [args.ndc]
    else:
        community_ids = {0}
        for row in main_db["Communities"].find({}, {"id": 1}):
            ndc = row.get("id")
            if type(ndc) is int:
                community_ids.add(ndc)
        community_ids = sorted(community_ids)

    total_scanned = total_updated = total_on_board = 0
    for ndc in community_ids:
        users = client[f"x{ndc}"]["Users"]
        scanned = updated = on_board = 0
        ops = []
        cursor = users.find(
            {"checkInHistory": {"$exists": True, "$ne": {}}},
            {"id": 1, "checkInHistory": 1},
        )
        for row in cursor:
            scanned += 1
            uid = row.get("id")
            result = _last_and_streak(row.get("checkInHistory"), today, yesterday)
            if result is None or uid is None:
                continue
            last, streak = result
            if streak > 0:
                on_board += 1
            ops.append(
                UpdateOne(
                    {"id": uid},
                    {
                        "$set": {
                            "lastCheckInDate": last,
                            "consecutiveDaysOfCheckIns": streak,
                        }
                    },
                )
            )
            if len(ops) >= BATCH:
                if not args.dry_run:
                    users.bulk_write(ops, ordered=False)
                updated += len(ops)
                ops = []
        if ops:
            if not args.dry_run:
                users.bulk_write(ops, ordered=False)
            updated += len(ops)
        print(f"x{ndc}: scanned={scanned} updated={updated} on_board={on_board}")
        total_scanned += scanned
        total_updated += updated
        total_on_board += on_board

    client.close()
    verb = "would update" if args.dry_run else "updated"
    print(
        f"\nDone. scanned={total_scanned} {verb}={total_updated} "
        f"on_board={total_on_board}"
    )
    if args.dry_run:
        print("Dry run: nothing was written. Re-run without --dry-run to apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
