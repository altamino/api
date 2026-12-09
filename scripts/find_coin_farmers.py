"""Read-only forensic report: accounts that farmed coins through check-ins / lottery.

The vulnerability (AUDIT.md C-3) existed until commit dcc3c37 (2026-12-08):

* ``POST /g/s/wallet/daily-reward`` and ``/x{ndcId}/s/check-in`` credited coins
  using a *client-supplied* timezone, so a new ``checkInHistory`` date could be
  produced at will (the offset was not clamped at all).
* ``POST .../check-in/lottery`` compared against a single stored date, so
  alternating two dates passed the check every time.
* Coins were credited on every claim, per community, with no per-account guard.

Two independent data sources are combined:

1. ``CoinHistory`` in the main DB (reasons ``daily_reward`` / ``lottery_reward``).
   The ledger was added after the bug, so it only covers the later part of the
   vulnerable window. More than one lottery win per UTC day is already proof.
2. ``checkInHistory`` on every community ``Users`` document. The keys are dates
   chosen by the server at claim time. With the old unbounded ``timezone`` they
   could point arbitrarily into the past or future, and there can never be more
   distinct check-in days than the account has existed (+2 for timezone edges).
   This persists for the whole window, regardless of the ledger.

The script only reads. It prints a summary and writes a CSV sorted by evidence.

Usage::

    python scripts/find_coin_farmers.py                 # full scan + CSV
    python scripts/find_coin_farmers.py --skip-history  # ledger only (fast)
    python scripts/find_coin_farmers.py --since 2026-11-01 --until 2026-12-09
    python scripts/find_coin_farmers.py --ndc 0 --ndc 123 --top 100
"""

import argparse
import csv
import json
import os
import re
from datetime import UTC, date, datetime, timedelta

from pymongo import ASCENDING, MongoClient
from pymongo.errors import ConfigurationError, PyMongoError

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LEDGER_REASONS = ("daily_reward", "lottery_reward")
# A real UTC offset is at most ~1 day, so at most today+1 can appear legitimately.
TZ_EDGE_DAYS = 2
MAX_SCAN = 100000  # safety cap for the per-community user cursor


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
    client = MongoClient(uri, serverSelectionTimeoutMS=8000, connectTimeoutMS=8000)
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


def _parse_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value).date()
        except ValueError:
            try:
                return datetime.strptime(value[:10], "%Y-%m-%d").date()
            except ValueError:
                return None
    return None


def _ledger_stats(coin_history, since: str | None, until: str | None) -> dict:
    """uid -> {reason: {total, days, max_per_day, dup_days, amount}}."""
    match: dict = {"reason": {"$in": list(LEDGER_REASONS)}}
    if since or until:
        window = {}
        if since:
            window["$gte"] = f"{since}T00:00:00Z"
        if until:
            window["$lt"] = f"{until}T00:00:00Z"
        match["createdTime"] = window

    pipeline = [
        {"$match": match},
        {
            "$addFields": {
                "day": {
                    "$dateToString": {
                        "format": "%Y-%m-%d",
                        "date": {
                            "$dateFromString": {
                                "dateString": "$createdTime",
                                "onError": None,
                                "onNull": None,
                            }
                        },
                    }
                },
                "amount": {"$ifNull": ["$amount", 0]},
            }
        },
        {
            "$group": {
                "_id": {"uid": "$uid", "reason": "$reason", "day": "$day"},
                "claims": {"$sum": 1},
                "amount": {"$sum": "$amount"},
            }
        },
        {
            "$group": {
                "_id": {"uid": "$_id.uid", "reason": "$_id.reason"},
                "total": {"$sum": "$claims"},
                "days": {"$sum": 1},
                "max_per_day": {"$max": "$claims"},
                "amount": {"$sum": "$amount"},
                "dup_days": {"$sum": {"$cond": [{"$gt": ["$claims", 1]}, 1, 0]}},
            }
        },
    ]

    result: dict = {}
    for row in coin_history.aggregate(pipeline, allowDiskUse=True):
        key = row["_id"]
        uid, reason = key.get("uid"), key.get("reason")
        if not uid:
            continue
        result.setdefault(uid, {})[reason] = {
            "total": int(row.get("total") or 0),
            "days": int(row.get("days") or 0),
            "max_per_day": int(row.get("max_per_day") or 0),
            "dup_days": int(row.get("dup_days") or 0),
            "amount": round(float(row.get("amount") or 0.0), 2),
        }
    return result


def _ledger_ndc_day_stats(coin_history, since: str | None, until: str | None) -> dict:
    """uid -> {reason: max claims for one community on one UTC day}.

    A fixed real timezone can make at most two local dates fall inside one UTC
    day, so more than two claims of the same community within a UTC day is
    impossible without the unbounded-timezone bug.
    """
    match: dict = {"reason": {"$in": list(LEDGER_REASONS)}}
    if since or until:
        window = {}
        if since:
            window["$gte"] = f"{since}T00:00:00Z"
        if until:
            window["$lt"] = f"{until}T00:00:00Z"
        match["createdTime"] = window

    pipeline = [
        {"$match": match},
        {
            "$addFields": {
                "day": {
                    "$dateToString": {
                        "format": "%Y-%m-%d",
                        "date": {
                            "$dateFromString": {
                                "dateString": "$createdTime",
                                "onError": None,
                                "onNull": None,
                            }
                        },
                    }
                }
            }
        },
        {
            "$group": {
                "_id": {
                    "uid": "$uid",
                    "reason": "$reason",
                    "ndc": "$ndcId",
                    "day": "$day",
                },
                "claims": {"$sum": 1},
            }
        },
        {
            "$group": {
                "_id": {"uid": "$_id.uid", "reason": "$_id.reason"},
                "max_per_ndc_day": {"$max": "$claims"},
            }
        },
    ]

    result: dict = {}
    for row in coin_history.aggregate(pipeline, allowDiskUse=True):
        key = row["_id"]
        uid, reason = key.get("uid"), key.get("reason")
        if not uid:
            continue
        result.setdefault(uid, {})[reason] = int(row.get("max_per_ndc_day") or 0)
    return result


def _community_ids(client, main_db, only: list[int] | None) -> list[int]:
    if only:
        return sorted(set(only))
    ids = {0}
    for row in main_db["Communities"].find({}, {"id": 1}):
        ndc = row.get("id")
        if type(ndc) is int:
            ids.add(ndc)
    return sorted(ids)


def _account_created(users) -> dict:
    """uid -> global ``createdTime``.

    This is the account registration date when it is accurate, but a few
    documents were evidently re-created later (their community profiles are
    older), so it must be cross-checked with the earliest community profile.
    """
    created: dict = {}
    for row in users.find({}, {"id": 1, "createdTime": 1}):
        uid = row.get("id")
        day = _parse_date(row.get("createdTime"))
        if uid and day:
            created[uid] = day
    return created


def _platform_floor(users) -> date | None:
    """A lower bound for any legitimate account date (earliest registration)."""
    row = users.find_one(
        {"createdTime": {"$type": "string"}},
        {"createdTime": 1},
        sort=[("createdTime", ASCENDING)],
    )
    earliest = _parse_date((row or {}).get("createdTime"))
    return earliest - timedelta(days=30) if earliest else None


def _history_stats(
    client, community_ids, today: date, account_created: dict, floor: date | None
):
    """uid -> check-in anomalies across every community document.

    Baseline choice matters:

    * The global ``createdTime`` is sometimes later than the account's actual
      activity (community profiles can be months older), so it is used only
      when no community profile predates it (``global_reliable``).
    * The earliest community profile is the next-best anchor, but before the
      fix a join copied the whole ``x0`` profile (including ``checkInHistory``)
      into the new community document, so history can predate the join by an
      unknown margin. Discrepancies against this anchor stay in the
      ``probable`` tier.
    * Only truly impossible values are proof: future dates, dates before the
      earliest possible registration, and more distinct days than the account
      has existed when ``createdTime`` is confirmed reliable.
    """
    tomorrow = today + timedelta(days=TZ_EDGE_DAYS)
    tomorrow_str = tomorrow.strftime("%Y-%m-%d")
    floor_str = floor.strftime("%Y-%m-%d") if floor else None
    stats: dict = {}
    scanned = 0
    skipped_cap = 0

    for ndc in community_ids:
        users = client[f"x{ndc}"]["Users"]
        cursor = users.find(
            {"checkInHistory": {"$exists": True, "$ne": {}}},
            {"id": 1, "checkInHistory": 1, "reputation": 1, "createdTime": 1},
        )
        per_community = 0
        for row in cursor:
            per_community += 1
            if per_community > MAX_SCAN:
                skipped_cap += 1
                break
            scanned += 1
            uid = row.get("id")
            history = row.get("checkInHistory")
            if not uid or not isinstance(history, dict):
                continue
            dates = [
                key
                for key, value in history.items()
                if value and isinstance(key, str) and DATE_RE.match(key)
            ]
            if not dates:
                continue

            n_dates = len(dates)
            future_far = sum(1 for day in dates if day > tomorrow_str)
            oldest, newest = min(dates), max(dates)
            doc_created = _parse_date(row.get("createdTime"))
            reputation = row.get("reputation")

            current = stats.get(uid)
            if current is None:
                current = {
                    "ndc": ndc,
                    "communities": 0,
                    "max_dates": 0,
                    "oldest_any": oldest,
                    "newest_any": newest,
                    "future_far": 0,
                    "min_doc_created": doc_created,
                    "reputation": None,
                }
                stats[uid] = current

            current["communities"] += 1
            current["oldest_any"] = min(current["oldest_any"], oldest)
            current["newest_any"] = max(current["newest_any"], newest)
            current["future_far"] = max(current["future_far"], future_far)
            if n_dates > current["max_dates"]:
                current["max_dates"] = n_dates
                current["ndc"] = ndc
            if doc_created and (
                current["min_doc_created"] is None
                or doc_created < current["min_doc_created"]
            ):
                current["min_doc_created"] = doc_created
            if isinstance(reputation, (int, float)):
                current["reputation"] = (
                    reputation
                    if current["reputation"] is None
                    else max(current["reputation"], reputation)
                )

    for uid, current in stats.items():
        global_created = account_created.get(uid)
        candidates = [
            day
            for day in (global_created, current["min_doc_created"])
            if day is not None
        ]
        anchor = min(candidates) if candidates else None
        global_reliable = bool(
            global_created
            and (
                current["min_doc_created"] is None
                or global_created <= current["min_doc_created"]
            )
        )
        oldest_date = _parse_date(current["oldest_any"])

        age_anchor = (today - anchor).days if anchor else None
        age_global = (today - global_created).days if global_created else None
        current["excess_anchor"] = (
            current["max_dates"] - (age_anchor + TZ_EDGE_DAYS)
            if age_anchor is not None
            else None
        )
        current["excess_global"] = (
            current["max_dates"] - (age_global + TZ_EDGE_DAYS)
            if global_reliable and age_global is not None
            else None
        )
        current["before_anchor"] = (
            (anchor - oldest_date).days if anchor and oldest_date else None
        )
        current["before_global"] = (
            (global_created - oldest_date).days
            if global_reliable and oldest_date
            else None
        )
        current["global_reliable"] = global_reliable
        current["too_old"] = bool(floor_str and current["oldest_any"] < floor_str)
        current["oldest"] = current["oldest_any"]
        current["newest"] = current["newest_any"]

    return stats, scanned, skipped_cap


def _fetch_users(users, uids: list[str]) -> dict:
    found: dict = {}
    for start in range(0, len(uids), 500):
        chunk = uids[start : start + 500]
        for row in users.find(
            {"id": {"$in": chunk}},
            {
                "_id": 0,
                "id": 1,
                "nickname": 1,
                "coins": 1,
                "status": 1,
                "createdTime": 1,
                "communityList": 1,
                "lastDailyClaimDate": 1,
                "lastLotteryDate": 1,
            },
        ):
            found[row.get("id")] = row
    return found


def _evaluate(uid, led, hist, user, today) -> tuple[int, list[str], dict]:
    flags: list[str] = []
    score = 0
    daily = led.get("daily_reward", {})
    lottery = led.get("lottery_reward", {})
    community_count = len(
        [n for n in (user.get("communityList") or []) if type(n) is int and n > 0]
    )
    created = _parse_date(user.get("createdTime"))
    account_age_days = (today - created).days if created else None

    # --- proof-level signals -------------------------------------------------
    if (lottery.get("max_per_day") or 0) > 2:
        flags.append(f"lottery_{lottery['max_per_day']}_per_utc_day")
        score += 160
    elif lottery.get("dup_days"):
        # two local dates can legitimately fall in one UTC day; keep it probable
        flags.append(f"lottery_two_per_utc_day:{lottery['dup_days']}")
        score += 30
    if (daily.get("max_per_ndc_day") or 0) > 2:
        flags.append(f"daily_{daily['max_per_ndc_day']}_in_one_community_per_utc_day")
        score += 160
    if hist:
        if hist.get("future_far"):
            flags.append(f"checkin_dates_beyond_tz:{hist['future_far']}")
            score += 220
        if hist.get("too_old"):
            flags.append(f"checkin_date_before_platform:{hist['oldest']}")
            score += 200
        if (hist.get("excess_global") or 0) > 0:
            flags.append(f"checkin_days_over_account_age:+{hist['excess_global']}")
            score += 120 + min(hist["excess_global"], 200)
        if (hist.get("before_global") or 0) > TZ_EDGE_DAYS:
            flags.append(f"checkin_before_account:{hist['before_global']}d")
            score += 120

    # --- probable signals ----------------------------------------------------
    if hist:
        if (hist.get("excess_anchor") or 0) > 0:
            flags.append(
                f"checkin_days_over_observed_lifespan:+{hist['excess_anchor']}"
            )
            score += 40 + min(hist["excess_anchor"], 100)
        if (hist.get("before_anchor") or 0) > TZ_EDGE_DAYS:
            flags.append(f"checkin_before_observed_lifespan:{hist['before_anchor']}d")
            score += 30
    if daily:
        days = daily.get("days") or 0
        total = daily.get("total") or 0
        max_per_day = daily.get("max_per_day") or 0
        baseline = max(community_count, 1)
        if days and total - days * baseline >= 10 and total > days * baseline * 2:
            flags.append(f"daily_claims_over_memberships:{total}>{days}x{baseline}")
            score += 40
        if max_per_day >= 30:
            flags.append(f"daily_max_per_utc_day:{max_per_day}")
            score += 30
    if (
        lottery.get("total", 0) > 1
        and lottery.get("days") == 1
        and (lottery.get("max_per_day") or 0) <= 2
    ):
        flags.append("lottery_all_on_one_day")
        score += 20

    confirmed = bool(
        (lottery.get("max_per_day") or 0) > 2
        or (daily.get("max_per_ndc_day") or 0) > 2
        or (hist and hist.get("future_far"))
        or (hist and hist.get("too_old"))
        or (hist and (hist.get("excess_global") or 0) > 0)
        or (hist and (hist.get("before_global") or 0) > TZ_EDGE_DAYS)
    )
    tier = "confirmed" if confirmed else ("probable" if flags else "clean")
    face_value = round(
        float(daily.get("amount", 0.0)) + float(lottery.get("amount", 0.0)), 2
    )

    metrics = {
        "uid": uid,
        "tier": tier,
        "nickname": user.get("nickname"),
        "status": user.get("status"),
        "coins_balance": round(float(user.get("coins") or 0.0), 2),
        "generated_amount": face_value,
        "account_age_days": account_age_days,
        "account_created": user.get("createdTime"),
        "communities_now": community_count,
        "last_daily_claim": user.get("lastDailyClaimDate"),
        "last_lottery": user.get("lastLotteryDate"),
        "daily_claims": daily.get("total", 0),
        "daily_days": daily.get("days", 0),
        "daily_max_per_day": daily.get("max_per_day", 0),
        "daily_max_per_ndc_day": daily.get("max_per_ndc_day", 0),
        "daily_amount": daily.get("amount", 0.0),
        "lottery_claims": lottery.get("total", 0),
        "lottery_days": lottery.get("days", 0),
        "lottery_max_per_day": lottery.get("max_per_day", 0),
        "lottery_amount": lottery.get("amount", 0.0),
        "checkin_max_dates": (hist or {}).get("max_dates", 0),
        "checkin_future_dates": (hist or {}).get("future_far", 0),
        "checkin_too_old": (hist or {}).get("too_old", False),
        "checkin_excess_global": (hist or {}).get("excess_global"),
        "checkin_before_account_days": (hist or {}).get("before_global"),
        "checkin_excess_observed": (hist or {}).get("excess_anchor"),
        "checkin_before_observed_days": (hist or {}).get("before_anchor"),
        "checkin_global_reliable": (hist or {}).get("global_reliable"),
        "checkin_communities": (hist or {}).get("communities", 0),
        "checkin_worst_ndc": (hist or {}).get("ndc"),
        "checkin_oldest": (hist or {}).get("oldest"),
        "checkin_newest": (hist or {}).get("newest"),
        "reputation": (hist or {}).get("reputation"),
        "score": score,
        "flags": "; ".join(flags),
    }
    return score, flags, metrics


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only report of accounts that farmed check-in/lottery coins."
    )
    parser.add_argument("--uri", help="MongoDB connection string (overrides env)")
    parser.add_argument("--db", help="main database name (overrides env)")
    parser.add_argument(
        "--ndc", type=int, action="append", help="scan only this community (repeatable)"
    )
    parser.add_argument(
        "--skip-history",
        action="store_true",
        help="ledger only; skip community Users scan",
    )
    parser.add_argument("--since", help="ledger lower bound, YYYY-MM-DD (inclusive)")
    parser.add_argument("--until", help="ledger upper bound, YYYY-MM-DD (exclusive)")
    parser.add_argument(
        "--min-score", type=int, default=1, help="only report score >= N (default 1)"
    )
    parser.add_argument(
        "--top", type=int, default=50, help="rows to print (default 50)"
    )
    parser.add_argument(
        "--output", default=None, help="CSV path (default coin_farmers_<date>.csv)"
    )
    parser.add_argument("--json-out", default=None, help="optional JSON path")
    parser.add_argument(
        "--include-clean", action="store_true", help="include accounts with score 0"
    )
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

    today = datetime.now(UTC).date()
    print(
        f"db={dbname} today(UTC)={today} history={'off' if args.skip_history else 'on'}"
    )
    main_db = client[dbname]

    try:
        ledger = _ledger_stats(main_db["CoinHistory"], args.since, args.until)
        ndc_day = _ledger_ndc_day_stats(main_db["CoinHistory"], args.since, args.until)
    except PyMongoError as exc:
        client.close()
        print(f"CoinHistory aggregation failed: {exc}")
        return 2
    for uid, reasons in ndc_day.items():
        for reason, max_per_ndc_day in reasons.items():
            ledger.setdefault(uid, {}).setdefault(reason, {})["max_per_ndc_day"] = (
                max_per_ndc_day
            )
    print(f"ledger: {len(ledger)} accounts with check-in/lottery rewards")

    history: dict = {}
    scanned = skipped_cap = 0
    if not args.skip_history:
        community_ids = _community_ids(client, main_db, args.ndc)
        print(f"history: scanning {len(community_ids)} community databases")
        account_created = _account_created(main_db["Users"])
        floor = _platform_floor(main_db["Users"])
        history, scanned, skipped_cap = _history_stats(
            client, community_ids, today, account_created, floor
        )
        print(
            f"history: {scanned} user documents scanned, {len(history)} with check-ins"
        )
        if skipped_cap:
            print(
                f"history: {skipped_cap} communities hit the {MAX_SCAN} per-community cap"
            )

    suspects = set(ledger) | set(history)
    users = _fetch_users(
        main_db["Users"], sorted(u for u in suspects if isinstance(u, str))
    )

    rows = []
    for uid in suspects:
        user = users.get(uid, {})
        score, _flags, metrics = _evaluate(
            uid, ledger.get(uid, {}), history.get(uid), user, today
        )
        if score <= 0 and not args.include_clean:
            continue
        if score < args.min_score:
            continue
        rows.append(metrics)

    rows.sort(
        key=lambda r: (
            r["tier"] == "confirmed",
            r["score"],
            r["coins_balance"],
            r["daily_claims"] + r["lottery_claims"],
        ),
        reverse=True,
    )
    confirmed = sum(1 for r in rows if r["tier"] == "confirmed")
    probable = sum(1 for r in rows if r["tier"] == "probable")
    print(f"suspects: {len(rows)} total ({confirmed} confirmed, {probable} probable)")

    output = args.output or f"coin_farmers_{today.strftime('%Y-%m-%d')}.csv"
    if rows:
        with open(output, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        print(f"wrote {len(rows)} rows to {output}")
    else:
        print("no suspicious accounts matched the thresholds")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(rows, handle, ensure_ascii=False, indent=2)
        print(f"wrote JSON to {args.json_out}")

    show = rows[: max(args.top, 0)]
    if show:
        print(
            "\nuid                                    tier       score  coins    daily  lottery  flags"
        )
        for row in show:
            print(
                f"{str(row['uid'])[:38]:38} {row['tier']:10} {row['score']:5} "
                f"{row['coins_balance']:8.2f} {row['daily_claims']:6} "
                f"{row['lottery_claims']:7}  {row['flags']}"
            )

    client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
