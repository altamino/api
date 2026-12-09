"""Read-only forensic report: suspected bots and inauthentic accounts.

This complements ``scripts/find_coin_farmers.py`` (which targeted the check-in /
lottery coin vulnerability). Here the goal is to surface *automation* and
*inauthentic accounts*, independent of whether they farmed coins.

Four independent classes are produced, in priority order:

1. ``fake_member_farm`` (high confidence)
   Accounts that exist only to inflate a community's member count. Detected by
   combining "inactive-new" status (created recently, never registered a push
   device, never viewed a profile, never touched the coin ledger, never posted)
   with membership in a community where such accounts are an abnormal share of
   the known membership, plus at least one bot identity signal (shared password,
   disposable/sandbox email, missing language).

2. ``multi_account_join_farm`` (high confidence)
   Accounts that share one password with dozens of siblings, register almost no
   devices, and each join 40+ communities. This is a scripted cluster operated
   by a single actor; several of these actors are community agents.

3. ``scripted_engagement`` (medium confidence)
   Accounts that post hundreds of near-identical welcome comments on profiles
   and/or crawl hundreds of profiles. The behaviour is automated; the account
   may still be operated by a human running a macro.

4. ``mass_join_watchlist`` (medium confidence)
   Single-credential accounts that joined 120+ communities without ever
   registering a push device. There is no official web client, so an active
   account with no device most likely talks to the API directly (a script or
   bulk-join helper). Device rows are also removed on logout and push can be
   disabled, so these are marked as "likely" and flagged for review.

The script only reads. It prints a summary and writes CSV + JSON + Markdown.

Usage::

    python scripts/find_bots.py
    python scripts/find_bots.py --skip-content
    python scripts/find_bots.py --since-days 30 --top 60
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from pymongo import MongoClient
from pymongo.errors import ConfigurationError, PyMongoError

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
COMM_DB_RE = re.compile(r"^x\d+$")

# Communities where inactive-new accounts reach this share are treated as
# inflated. The floor avoids flagging tiny/dead communities.
SUSPICIOUS_MIN_INACTIVE = 50
SUSPICIOUS_MIN_RATIO = 0.40

# A password shared by at least this many accounts is a cluster.
CLUSTER_MIN_SIZE = 5
# Clusters that join this many communities on average are join farms.
CLUSTER_MIN_AVG_COMMUNITIES = 40
# Clusters with more real devices than this are not treated as scripted.
CLUSTER_MAX_DEVICE_SHARE = 0.35

# Scripted engagement thresholds.
WELCOME_MIN_COMMENTS = 200
WELCOME_MAX_UNIQUE_SHARE = 0.20
WELCOME_MIN_PROFILE_SHARE = 0.70
VISIT_MIN_VISITS = 500
VISIT_MIN_OWNERS = 400

# Single-credential mass-join watchlist.
MASS_JOIN_MIN_COMMUNITIES = 120

MAX_SCAN = 100000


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


def _as_list(value) -> list:
    """communityList / memberList are stored as JSON strings or as lists."""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _cid(value) -> str:
    return str(value)


def _safe_float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _trailing_digits(email: str) -> str:
    """Return the trailing 2-4 digit token of an email local part, if any."""
    local = (email or "").split("@")[0]
    match = re.search(r"(\d{2,4})$", local)
    return match.group(1) if match else ""


def _role_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _is_staff(user: dict) -> bool:
    """Official / verified / staff accounts are never reported as bots."""
    if user.get("isTeamMember") in (True, "True"):
        return True
    if user.get("isVerified") in (True, "True"):
        return True
    if _role_int(user.get("role")) != 0:
        return True
    return (user.get("email") or "").lower().endswith("@altamino.top")


def _load_recent_uid_set(reports_dir: str, pattern: str) -> set[str]:
    paths = sorted(glob.glob(os.path.join(reports_dir, pattern)))
    if not paths:
        return set()
    uids: set[str] = set()
    try:
        with open(paths[-1], newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                uid = (row.get("uid") or "").strip()
                if uid:
                    uids.add(uid)
    except OSError:
        return set()
    return uids


def _collect_identity(db) -> tuple[dict, dict, dict, dict, dict]:
    """Return users, devices, profile visits, coin stats, password clusters."""
    users: dict[str, dict] = {}
    for row in db["Users"].find(
        {},
        {
            "_id": 0,
            "id": 1,
            "nickname": 1,
            "aminoId": 1,
            "email": 1,
            "passwordHash": 1,
            "createdTime": 1,
            "communityList": 1,
            "lang": 1,
            "status": 1,
            "verificationStatus": 1,
            "coins": 1,
            "role": 1,
            "isTeamMember": 1,
            "lastDailyClaimDate": 1,
            "lastLotteryDate": 1,
        },
    ):
        uid = row.get("id")
        if isinstance(uid, str) and uid:
            users[uid] = row

    ids = set(users)

    devices: dict[str, set] = defaultdict(set)
    for row in db["Devices"].find({}, {"_id": 0, "uid": 1, "deviceId": 1}):
        uid = row.get("uid")
        if uid in ids:
            devices[uid].add(row.get("deviceId"))

    visits: dict[str, dict] = {}
    for row in db["ProfileVisits"].aggregate(
        [
            {
                "$group": {
                    "_id": "$visitor",
                    "visits": {"$sum": 1},
                    "owners": {"$addToSet": "$owner"},
                }
            }
        ]
    ):
        visits[row["_id"]] = {
            "visits": row.get("visits", 0),
            "owners": len([o for o in row.get("owners", []) if o]),
        }

    coin: dict[str, dict] = defaultdict(
        lambda: {"daily": 0, "lottery": 0, "ndc": set(), "amount": 0.0}
    )
    for row in db["CoinHistory"].aggregate(
        [
            {"$match": {"reason": {"$in": ["daily_reward", "lottery_reward"]}}},
            {
                "$group": {
                    "_id": {"uid": "$uid", "reason": "$reason"},
                    "claims": {"$sum": 1},
                    "ndc": {"$addToSet": "$ndcId"},
                    "amount": {
                        "$sum": {
                            "$convert": {
                                "input": "$amount",
                                "to": "double",
                                "onError": 0,
                                "onNull": 0,
                            }
                        }
                    },
                }
            },
        ]
    ):
        uid = (row.get("_id") or {}).get("uid")
        if uid not in ids:
            continue
        bucket = coin[uid]
        reason = (row.get("_id") or {}).get("reason")
        if reason == "daily_reward":
            bucket["daily"] += row.get("claims", 0)
        elif reason == "lottery_reward":
            bucket["lottery"] += row.get("claims", 0)
        bucket["ndc"].update(row.get("ndc", []))
        bucket["amount"] += _safe_float(row.get("amount"))

    clusters: dict[str, list[str]] = defaultdict(list)
    for uid, user in users.items():
        pw = user.get("passwordHash")
        if isinstance(pw, str) and pw and pw != "None":
            clusters[pw].append(uid)

    return users, devices, visits, coin, clusters


def _collect_content(
    client,
) -> tuple[dict[str, dict], Counter, set[str], set[str]]:
    """Aggregate comments/blogs per author across all community databases."""
    comment_stats: dict[str, dict] = defaultdict(
        lambda: {"n": 0, "unique": set(), "profile": 0}
    )
    blog_counts: Counter = Counter()
    dbnames = [name for name in client.list_database_names() if COMM_DB_RE.match(name)]
    for name in dbnames:
        db = client[name]
        try:
            collections = set(db.list_collection_names())
        except PyMongoError:
            continue
        if "Comments" in collections:
            for row in (
                db["Comments"]
                .find({}, {"_id": 0, "authorId": 1, "content": 1, "rootId": 1})
                .limit(MAX_SCAN)
            ):
                author = row.get("authorId")
                if not isinstance(author, str):
                    continue
                stat = comment_stats[author]
                stat["n"] += 1
                content = (row.get("content") or "").strip()[:120]
                if content:
                    stat["unique"].add(content)
                if (row.get("rootId") or "").startswith("profile:"):
                    stat["profile"] += 1
        if "Blogs" in collections:
            for row in db["Blogs"].find({}, {"_id": 0, "authorId": 1}).limit(MAX_SCAN):
                author = row.get("authorId")
                if isinstance(author, str):
                    blog_counts[author] += 1
    commenters = set(comment_stats)
    bloggers = set(blog_counts)
    return comment_stats, blog_counts, commenters, bloggers


def _collect_communities(db) -> list[dict]:
    rows = []
    for row in db["Communities"].find(
        {},
        {"_id": 0, "id": 1, "name": 1, "agent": 1, "memberList": 1, "membersCount": 1},
    ):
        members = {_cid(x) for x in _as_list(row.get("memberList"))}
        rows.append(
            {
                "id": _cid(row.get("id")),
                "name": row.get("name"),
                "agent": row.get("agent"),
                "members": members,
                "members_count": row.get("membersCount"),
            }
        )
    return rows


def _minute_key(value) -> str:
    return str(value or "")[:16]


def _classify(
    users,
    devices,
    visits,
    coin,
    clusters,
    comment_stats,
    blog_counts,
    communities,
    *,
    cutoff: str,
    include_content: bool,
) -> tuple[list[dict], dict]:
    ids = set(users)
    commenters = set(comment_stats)
    bloggers = set(blog_counts)
    agent_uids = {
        comm.get("agent")
        for comm in communities
        if isinstance(comm.get("agent"), str)
        and comm.get("agent") not in (None, "", "None")
    }

    # signup bursts (per minute)
    per_minute = Counter(_minute_key(u.get("createdTime")) for u in users.values())
    per_minute.pop("", None)

    # password cluster stats
    cluster_stats: dict[str, dict] = {}
    for pw, members in clusters.items():
        if len(members) < CLUSTER_MIN_SIZE:
            continue
        with_device = sum(1 for uid in members if devices.get(uid))
        avg_comm = sum(
            len(_as_list(users[uid].get("communityList"))) for uid in members
        ) / len(members)
        cluster_stats[pw] = {
            "size": len(members),
            "device_share": with_device / len(members),
            "avg_communities": avg_comm,
        }

    def cluster_for(uid: str) -> tuple[int, dict | None]:
        pw = users[uid].get("passwordHash")
        if not isinstance(pw, str):
            return 0, None
        return len(clusters.get(pw, [])), cluster_stats.get(pw)

    def is_inactive_new(uid: str) -> bool:
        user = users[uid]
        if str(user.get("createdTime") or "") < cutoff:
            return False
        if devices.get(uid) or uid in visits or uid in coin:
            return False
        return not (include_content and (uid in commenters or uid in bloggers))

    inactive = {uid for uid in ids if is_inactive_new(uid)}

    # communities inflated by inactive-new accounts
    suspicious: dict[str, dict] = {}
    for comm in communities:
        known = comm["members"]
        if len(known) < SUSPICIOUS_MIN_INACTIVE:
            continue
        inactive_count = len(known & inactive)
        if inactive_count < SUSPICIOUS_MIN_INACTIVE:
            continue
        ratio = inactive_count / len(known)
        if ratio < SUSPICIOUS_MIN_RATIO:
            continue
        suspicious[comm["id"]] = {
            "name": comm.get("name"),
            "inactive": inactive_count,
            "known": len(known),
            "ratio": ratio,
            "members_count": comm.get("members_count"),
        }

    def bot_identity(uid: str) -> tuple[bool, list[str]]:
        user = users[uid]
        flags = []
        pw = user.get("passwordHash")
        size = len(clusters.get(pw, [])) if isinstance(pw, str) and pw else 0
        if size >= 3:
            flags.append(f"shared_password:{size}")
        if (user.get("email") or "").endswith("sandbox.zazamail.link"):
            flags.append("sandbox_email")
        if user.get("lang") in (None, "None", ""):
            flags.append("lang_missing")
        return bool(flags), flags

    rows: list[dict] = []
    claimed: set[str] = set()

    # --- class 1: fake member farm -----------------------------------------
    for uid in sorted(inactive):
        user = users[uid]
        if _is_staff(user):
            continue
        joined = {_cid(x) for x in _as_list(user.get("communityList"))}
        hit = joined & set(suspicious)
        if not hit:
            continue
        ok, identity_flags = bot_identity(uid)
        if not ok:
            continue
        burst = per_minute.get(_minute_key(user.get("createdTime")), 0)
        flags = ["inactive_new", "joined_suspicious:" + ",".join(sorted(hit))]
        flags += identity_flags
        if burst >= 10:
            flags.append(f"signup_burst:{burst}/min")
        if len(joined) <= 2:
            flags.append(f"communities:{len(joined)}")
        claimed.add(uid)
        rows.append(
            _row(
                uid,
                user,
                "fake_member_farm",
                "high",
                100,
                devices,
                visits,
                coin,
                comment_stats,
                blog_counts,
                cluster_stats,
                clusters,
                flags,
            )
        )

    # --- class 2: multi-account join farm ----------------------------------
    for pw, stat in sorted(cluster_stats.items(), key=lambda kv: -kv[1]["size"]):
        if stat["device_share"] > CLUSTER_MAX_DEVICE_SHARE:
            continue
        if stat["avg_communities"] < CLUSTER_MIN_AVG_COMMUNITIES:
            continue
        for uid in clusters[pw]:
            if uid in claimed or _is_staff(users[uid]):
                continue
            claimed.add(uid)
            flags = [
                f"shared_password:{stat['size']}",
                f"cluster_devices:{stat['device_share'] * 100:.0f}%",
                f"cluster_avg_communities:{stat['avg_communities']:.0f}",
            ]
            rows.append(
                _row(
                    uid,
                    users[uid],
                    "multi_account_join_farm",
                    "high",
                    85,
                    devices,
                    visits,
                    coin,
                    comment_stats,
                    blog_counts,
                    cluster_stats,
                    clusters,
                    flags,
                )
            )

    # --- class 3: scripted engagement --------------------------------------
    if include_content:
        for uid, stat in comment_stats.items():
            if uid in claimed or uid not in users or _is_staff(users[uid]):
                continue
            if uid in agent_uids:
                continue
            if stat["n"] < WELCOME_MIN_COMMENTS:
                continue
            unique_share = len(stat["unique"]) / stat["n"]
            profile_share = stat["profile"] / stat["n"]
            if unique_share > WELCOME_MAX_UNIQUE_SHARE:
                continue
            if profile_share < WELCOME_MIN_PROFILE_SHARE:
                continue
            claimed.add(uid)
            rows.append(
                _row(
                    uid,
                    users[uid],
                    "scripted_engagement",
                    "medium",
                    60,
                    devices,
                    visits,
                    coin,
                    comment_stats,
                    blog_counts,
                    cluster_stats,
                    clusters,
                    [
                        f"welcome_comments:{stat['n']}",
                        f"unique_comments:{len(stat['unique'])}",
                        f"profile_targets:{stat['profile']}",
                    ],
                )
            )
        for uid, stat in visits.items():
            if uid in claimed or uid not in users or _is_staff(users[uid]):
                continue
            if uid in agent_uids:
                continue
            if stat["visits"] < VISIT_MIN_VISITS or stat["owners"] < VISIT_MIN_OWNERS:
                continue
            claimed.add(uid)
            rows.append(
                _row(
                    uid,
                    users[uid],
                    "scripted_engagement",
                    "medium",
                    50,
                    devices,
                    visits,
                    coin,
                    comment_stats,
                    blog_counts,
                    cluster_stats,
                    clusters,
                    [
                        f"profile_visits:{stat['visits']}",
                        f"distinct_profiles:{stat['owners']}",
                    ],
                )
            )

    # --- class 4: mass-join accounts ---------------------------------------
    # Accounts with unique passwords that join a huge number of communities
    # without ever registering a device. A shared trailing-digit email token
    # (e.g. "...138@gmail.com") reveals a coordinated network; isolated ones
    # stay on the low-confidence watchlist.
    mass_candidates: dict[str, list] = defaultdict(list)
    for uid, user in users.items():
        if uid in claimed or _is_staff(user):
            continue
        if uid in agent_uids:
            continue
        communities_joined = _as_list(user.get("communityList"))
        if len(communities_joined) < MASS_JOIN_MIN_COMMUNITIES:
            continue
        if devices.get(uid):
            continue
        size, _ = cluster_for(uid)
        if size > 1:
            continue
        mass_candidates[uid] = communities_joined

    network_groups: dict[str, list[str]] = defaultdict(list)
    for uid in mass_candidates:
        token = _trailing_digits(users[uid].get("email"))
        if token:
            network_groups[token].append(uid)

    networks: dict[str, list[str]] = {
        token: uids for token, uids in network_groups.items() if len(uids) >= 5
    }
    network_members = {uid for uids in networks.values() for uid in uids}

    for token, uids in sorted(networks.items(), key=lambda kv: -len(kv[1])):
        for uid in uids:
            claimed.add(uid)
            rows.append(
                _row(
                    uid,
                    users[uid],
                    "email_network_join_farm",
                    "high",
                    85,
                    devices,
                    visits,
                    coin,
                    comment_stats,
                    blog_counts,
                    cluster_stats,
                    clusters,
                    [
                        f"email_token:{token}",
                        f"network_size:{len(uids)}",
                        f"communities:{len(mass_candidates[uid])}",
                        "no_device",
                    ],
                )
            )

    for uid, communities_joined in mass_candidates.items():
        if uid in claimed or uid in network_members:
            continue
        claimed.add(uid)
        rows.append(
            _row(
                uid,
                users[uid],
                "mass_join_watchlist",
                "low",
                30,
                devices,
                visits,
                coin,
                comment_stats,
                blog_counts,
                cluster_stats,
                clusters,
                [
                    f"communities:{len(communities_joined)}",
                    "no_device",
                    "unique_password",
                ],
            )
        )

    rows.sort(
        key=lambda r: (
            {"high": 2, "medium": 1, "low": 0}[r["confidence"]],
            r["score"],
            r["communities"],
        ),
        reverse=True,
    )

    context = {
        "suspicious": suspicious,
        "clusters": cluster_stats,
        "networks": {token: len(uids) for token, uids in networks.items()},
        "inactive": len(inactive),
        "bursts": per_minute,
    }
    return rows, context


def _row(
    uid,
    user,
    klass,
    confidence,
    score,
    devices,
    visits,
    coin,
    comment_stats,
    blog_counts,
    cluster_stats,
    clusters,
    flags,
):
    joined = _as_list(user.get("communityList"))
    pv = visits.get(uid, {})
    ch = coin.get(uid, {})
    cs = comment_stats.get(uid, {})
    pw = user.get("passwordHash")
    size = len(clusters.get(pw, [])) if isinstance(pw, str) and pw else 0
    stat = cluster_stats.get(pw) if isinstance(pw, str) else None
    return {
        "uid": uid,
        "class": klass,
        "confidence": confidence,
        "score": score,
        "nickname": user.get("nickname"),
        "email": user.get("email"),
        "created": user.get("createdTime"),
        "lang": user.get("lang"),
        "status": user.get("status"),
        "verification": user.get("verificationStatus"),
        "coins_balance": round(_safe_float(user.get("coins")), 2),
        "communities": len(joined),
        "device_count": len(devices.get(uid, [])),
        "profile_visits": pv.get("visits", 0),
        "profiles_visited": pv.get("owners", 0),
        "comments": cs.get("n", 0),
        "unique_comments": len(cs.get("unique", [])),
        "blogs": blog_counts.get(uid, 0),
        "daily_claims": ch.get("daily", 0),
        "lottery_claims": ch.get("lottery", 0),
        "coin_amount": round(ch.get("amount", 0.0), 2),
        "password_cluster": size,
        "cluster_device_pct": round(stat["device_share"] * 100) if stat else "",
        "cluster_avg_communities": round(stat["avg_communities"]) if stat else "",
        "flags": "; ".join(flags),
    }


def _write_csv(path: str, rows: list[dict]) -> None:
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _write_markdown(
    path: str,
    rows: list[dict],
    context: dict,
    *,
    dbname: str,
    today: str,
    cutoff: str,
    coin_farmers: set[str],
    beneficiaries: set[str],
) -> None:
    by_class: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_class[row["class"]].append(row)

    def top(rows_, n=15):
        return rows_[:n]

    lines: list[str] = []
    lines.append("# Отчёт по ботам и неаутентичным аккаунтам")
    lines.append("")
    lines.append(f"- Дата: {today} (UTC)")
    lines.append(f"- База: `{dbname}`")
    lines.append(f"- Порог «новый аккаунт»: создан после {cutoff}")
    lines.append("- Режим: только чтение (ни один аккаунт не изменялся)")
    lines.append("")
    lines.append("## Кратко")
    lines.append("")
    lines.append("| Класс | Уверенность | Аккаунтов | Что это |")
    lines.append("|---|---|---:|---|")
    meta = {
        "fake_member_farm": (
            "высокая",
            "фейковые участники для накрутки состава сообщества",
        ),
        "multi_account_join_farm": (
            "высокая",
            "скриптовые сети мультиаккаунтов (один пароль, 40+ сообществ)",
        ),
        "email_network_join_farm": (
            "высокая",
            "сеть аккаунтов с общим email-маркером (100+ сообществ)",
        ),
        "scripted_engagement": (
            "средняя",
            "автоматические приветствия/просмотры профилей",
        ),
        "mass_join_watchlist": (
            "средняя",
            "массовые вступления без push-устройства (вероятно API-клиент)",
        ),
    }
    for klass in [
        "fake_member_farm",
        "multi_account_join_farm",
        "email_network_join_farm",
        "scripted_engagement",
        "mass_join_watchlist",
    ]:
        conf, desc = meta[klass]
        lines.append(
            f"| `{klass}` | {conf} | {len(by_class.get(klass, []))} | {desc} |"
        )
    lines.append(f"| **итого** | | **{len(rows)}** | |")
    lines.append("")

    # inflation
    if context["suspicious"]:
        lines.append("## Накрутка состава сообществ")
        lines.append("")
        lines.append(
            "| Сообщество | Неактивных новых | Известно участников | Доля | Всего в сообществе |"
        )
        lines.append("|---|---:|---:|---:|---:|")
        for cid, info in sorted(
            context["suspicious"].items(), key=lambda kv: -kv[1]["ratio"]
        ):
            lines.append(
                f"| {cid} — {info['name']} | {info['inactive']} | {info['known']} | "
                f"{info['ratio'] * 100:.0f}% | {info['members_count']} |"
            )
        lines.append("")
        lines.append(
            "В класс `fake_member_farm` попали только аккаунты с признаками бота "
            "(общий пароль, sandbox-почта или отсутствующий язык); единичные "
            "«молчаливые» аккаунты без этих признаков исключены."
        )
        lines.append("")

    # per class top
    titles = {
        "fake_member_farm": "1. Фейковые участники (fake_member_farm)",
        "multi_account_join_farm": "2. Скриптовые сети мультиаккаунтов (multi_account_join_farm)",
        "email_network_join_farm": "3. Сеть по email-маркеру (email_network_join_farm)",
        "scripted_engagement": "4. Автоматизированная активность (scripted_engagement)",
        "mass_join_watchlist": "5. Массовые вступления — список наблюдения (mass_join_watchlist)",
    }
    for klass, title in titles.items():
        group = by_class.get(klass, [])
        if not group:
            continue
        lines.append(f"## {title}")
        lines.append("")
        lines.append(f"Всего: **{len(group)}**.")
        lines.append("")
        if klass == "fake_member_farm":
            days = Counter(str(r.get("created") or "")[:10] for r in group)
            lines.append(
                "Созданы по дням: "
                + ", ".join(f"{d}: {n}" for d, n in sorted(days.items()))
            )
            lines.append("")
        lines.append(
            "| uid | nickname | создан | сообществ | устройств | визитов | корм. | кластер |"
        )
        lines.append("|---|---|---|---:|---:|---:|---:|---:|")
        for r in top(group):
            lines.append(
                f"| `{r['uid']}` | {r['nickname']} | {str(r.get('created') or '')[:10]} | "
                f"{r['communities']} | {r['device_count']} | {r['profile_visits']} | "
                f"{r['daily_claims'] + r['lottery_claims']} | {r['password_cluster']} |"
            )
        lines.append("")
        if len(group) > 15:
            lines.append(f"…и ещё {len(group) - 15} в CSV.")
            lines.append("")

    # clusters summary
    lines.append("## Кластеры по общему паролю")
    lines.append("")
    lines.append(
        "| Кластер (первые 10 символов хеша) | Аккаунтов | Устройства | Ср. сообществ |"
    )
    lines.append("|---|---:|---:|---:|")
    for pw, stat in sorted(context["clusters"].items(), key=lambda kv: -kv[1]["size"]):
        lines.append(
            f"| `{pw[:10]}` | {stat['size']} | {stat['device_share'] * 100:.0f}% | "
            f"{stat['avg_communities']:.0f} |"
        )
    lines.append("")

    # overlap
    lines.append("## Пересечение с отчётом по фарму монет")
    lines.append("")
    lines.append(
        f"- В `coin_farmers_confirmed`: {len({r['uid'] for r in rows} & coin_farmers)}"
    )
    lines.append(
        f"- В `beneficiaries`: {len({r['uid'] for r in rows} & beneficiaries)}"
    )
    lines.append("")
    lines.append(
        "Классы не взаимоисключающие по смыслу: часть мультиаккаунтов уже фигурировала "
        "в отчёте по монетам, но здесь они классифицированы как автоматизированные сети."
    )
    lines.append("")

    # method
    lines.append("## Методика")
    lines.append("")
    lines.append(
        "- **fake_member_farm**: аккаунт создан после порога, не имеет push-устройства, "
        "просмотров профилей, записей в журнале монет и публикаций; при этом он входит "
        "в сообщество, где такие «неактивные новые» составляют ≥40% известного состава "
        "(и их ≥50), и имеет хотя бы один признак бота: общий пароль (≥3 аккаунтов), "
        "sandbox-почта или отсутствующий язык."
    )
    lines.append(
        "- **multi_account_join_farm**: кластер из ≥5 аккаунтов с одинаковым хешем пароля, "
        "где ≤35% имеют устройство и среднее число сообществ ≥40."
    )
    lines.append(
        "- **email_network_join_farm**: ≥5 аккаунтов с уникальными паролями и общим числовым "
        "суффиксом в email (например, `138`), вступивших в 120+ сообществ без устройства."
    )
    lines.append(
        "- **scripted_engagement**: ≥200 комментариев при ≤20% уникальных и ≥70% адресованных "
        "профилям; либо ≥500 визитов в ≥400 разных профилей."
    )
    lines.append(
        "- **mass_join_watchlist**: ≥120 сообществ, нет push-устройства, пароль уникален; "
        "официального веб-клиента нет, поэтому это скорее прямой API/скрипт."
    )
    lines.append("")
    lines.append("## Ограничения")
    lines.append("")
    lines.append(
        "- Веб-версии нет, но `Devices` — это реестр push-токенов, а не лог входов: "
        "запись создаётся только при вызове `/device` и удаляется при выходе, "
        "а push может быть отключён. Поэтому «нет устройства» — сильный, но не "
        "абсолютный признак; для `mass_join_watchlist` он усилен массовыми вступлениями."
    )
    lines.append(
        "- `scripted_engagement` может быть живым человеком с макросом; это автоматизация, "
        "но не обязательно фейковый аккаунт."
    )
    lines.append(
        "- Всплеск регистраций 2026-12-07 в основном выглядит реальным: у ~74% новых "
        "аккаунтов есть устройство, языки и аватары различаются. Ферма сосредоточена "
        "в сообществе 295."
    )
    lines.append(
        "- Кластеры по общему паролю с малым средним числом сообществ (например, "
        "`4bc3955fcc`, `603a426a9f`) похожи на личные альты/общие пароли и не отнесены "
        "к фермам."
    )
    lines.append(
        "- Служебные/верифицированные аккаунты (`isTeamMember`, `isVerified`, `role≠0`, "
        "`@altamino.top`) и агенты сообществ не попадают в `scripted_engagement` и "
        "`mass_join_watchlist`. Исключение — организаторы ферм: если такой аккаунт сам "
        "управляет сетью с общим паролем, он остаётся в высокоуверенном классе."
    )
    lines.append("")

    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


CLASS_DESC_RU = {
    "fake_member_farm": "Фейковый участник (накрутка состава сообщества)",
    "multi_account_join_farm": "Мультиаккаунт-ферма (общий пароль, массовые вступления)",
    "email_network_join_farm": "Сеть аккаунтов с общим email-маркером",
    "scripted_engagement": "Автоматизированная активность (приветствия/визиты)",
    "mass_join_watchlist": "Массовые вступления без push-устройства (вероятно API-клиент)",
}

# class -> (confidence text, confidence %, risk, priority)
CLASS_META_RU = {
    "fake_member_farm": ("очень высокая", 95, "высокий", "P1"),
    "multi_account_join_farm": ("высокая", 88, "высокий", "P1"),
    "email_network_join_farm": ("высокая", 85, "высокий", "P1"),
    "scripted_engagement": ("средняя", 60, "средний", "P2"),
    "mass_join_watchlist": ("средняя", 60, "средний", "P2"),
}

ACTION_RU = {
    "fake_member_farm": "Заблокировать и удалить из сообщества; пересчитать membersCount/рейтинг",
    "multi_account_join_farm": "Заблокировать все аккаунты кластера; проверить сообщества его агентов",
    "email_network_join_farm": "Заблокировать все аккаунты сети",
    "scripted_engagement": "Проверить вручную: макрос или живой пользователь; при подтверждении — ограничить",
    "mass_join_watchlist": "Проверить активность; при подтверждении API-автоматизации — ограничить/бан",
}

SHORT_ACTION_RU = {
    "fake_member_farm": "Бан + очистка сообщества",
    "multi_account_join_farm": "Бан сети",
    "email_network_join_farm": "Бан сети",
    "scripted_engagement": "Ручная проверка",
    "mass_join_watchlist": "Проверить / ограничить",
}

VERDICT_RU = {
    "fake_member_farm": "БОТ",
    "multi_account_join_farm": "БОТ",
    "email_network_join_farm": "БОТ",
    "scripted_engagement": "АВТОМАТИЗАЦИЯ",
    "mass_join_watchlist": "ВЕРОЯТНО БОТ",
}


def _flag_map(flags: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for part in (flags or "").split("; "):
        if not part:
            continue
        if ":" in part:
            key, value = part.split(":", 1)
            parsed[key] = value
        else:
            parsed[part] = ""
    return parsed


def _top_communities(
    users: dict, uids: list[str], names: dict[str, str], limit: int = 5
) -> str:
    counter: Counter = Counter()
    for uid in uids:
        for cid in _as_list(users.get(uid, {}).get("communityList")):
            counter[_cid(cid)] += 1

    def label(cid: str) -> str:
        return f"{cid} {names.get(cid, '')}".strip()

    return "; ".join(f"{label(cid)} ({n})" for cid, n in counter.most_common(limit))


def _agent_map(communities: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    for comm in communities:
        agent = comm.get("agent")
        if isinstance(agent, str) and agent and agent != "None":
            label = f"{comm['id']} {comm.get('name') or ''}".strip()
            out[agent].append(label)
    return out


def _agents_in(users: dict, agent_map: dict[str, list[str]], uids) -> str:
    labels: list[str] = []
    for uid in uids:
        for comm in agent_map.get(uid, []):
            nickname = users.get(uid, {}).get("nickname")
            labels.append(f"{nickname} → {comm}")
    return "; ".join(dict.fromkeys(labels))


def _build_decision_rows(
    rows: list[dict],
    users: dict,
    communities: list[dict],
    clusters: dict[str, list[str]],
) -> list[dict]:
    agent_map = _agent_map(communities)
    community_names = {c["id"]: (c.get("name") or "") for c in communities}

    cluster_info: dict[str, dict] = {}
    for pw, uids in clusters.items():
        if len(uids) < CLUSTER_MIN_SIZE:
            continue
        cluster_info[pw] = {
            "targets": _top_communities(users, uids, community_names),
            "agents": _agents_in(users, agent_map, uids),
        }

    token_members: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        token = _flag_map(row.get("flags", "")).get("email_token")
        if token:
            token_members[token].append(row["uid"])
    token_info: dict[str, dict] = {}
    for token, uids in token_members.items():
        token_info[token] = {
            "targets": _top_communities(users, uids, community_names),
            "agents": _agents_in(users, agent_map, uids),
        }

    out: list[dict] = []
    for row in rows:
        uid = row["uid"]
        user = users.get(uid, {})
        flags = _flag_map(row.get("flags", ""))
        klass = row["class"]
        conf, conf_pct, risk, priority = CLASS_META_RU.get(klass, ("?", 0, "?", "P3"))
        pw = user.get("passwordHash")
        cinfo = cluster_info.get(pw, {}) if isinstance(pw, str) else {}
        token = flags.get("email_token", "")
        tinfo = token_info.get(token, {})

        if klass == "fake_member_farm":
            targets = ", ".join(
                f"{cid} {community_names.get(cid, '')}".strip()
                for cid in flags.get("joined_suspicious", "").split(",")
                if cid
            )
            net_agents = cinfo.get("agents", "")
        elif klass == "multi_account_join_farm":
            targets = cinfo.get("targets", "")
            net_agents = cinfo.get("agents", "")
        elif klass == "email_network_join_farm":
            targets = tinfo.get("targets", "")
            net_agents = tinfo.get("agents", "")
        else:
            targets = ""
            net_agents = ""

        agent_self = "; ".join(agent_map.get(uid, []))
        created = str(row.get("created") or "")[:10]

        signals: list[str] = []

        def add_signal(text: str, bucket: list[str] = signals) -> None:
            if text not in bucket:
                bucket.append(text)

        if "inactive_new" in flags:
            add_signal("0 устройств/визитов/монет/публикаций")
        if row["device_count"] == 0 and "inactive_new" not in flags:
            add_signal("нет устройства")
        cluster_size = int(row["password_cluster"] or 0)
        if cluster_size >= 3:
            add_signal(f"общий пароль на {cluster_size} акк.")
        if "sandbox_email" in flags:
            add_signal("одноразовая sandbox-почта")
        if "lang_missing" in flags:
            add_signal("не указан язык")
        if "signup_burst" in flags:
            add_signal(f"регистрация в пачке {flags['signup_burst']}")
        if row["communities"]:
            add_signal(f"{row['communities']} сообществ")
        if row["daily_claims"]:
            add_signal(f"{row['daily_claims']} daily-наград")
        if row["lottery_claims"]:
            add_signal(f"{row['lottery_claims']} лотерей")
        if row["comments"] >= 100:
            add_signal(
                f"{row['comments']} комментариев ({row['unique_comments']} уник.)"
            )
        if row["profile_visits"] >= 200:
            add_signal(
                f"{row['profile_visits']} визитов ({row['profiles_visited']} профилей)"
            )
        if row.get("in_coin_farmers"):
            add_signal("уже в coin_farmers")
        if row.get("in_beneficiaries"):
            add_signal("уже в beneficiaries")
        if agent_self:
            add_signal(f"агент сообщества: {agent_self}")

        if klass == "fake_member_farm":
            reason = (
                f"Фейковый участник: создан {created}, вступил в {targets or 'сообщество'}; "
                f"0 устройств/визитов/монет/публикаций; "
                f"общий пароль у {cluster_size} аккаунтов."
            )
        elif klass == "multi_account_join_farm":
            reason = (
                f"Мультиаккаунт: один из {cluster_size} аккаунтов с общим паролем; "
                f"{row['communities']} сообществ при {row['device_count']} устройствах; "
                f"{row['daily_claims']} daily-наград."
            )
        elif klass == "email_network_join_farm":
            reason = (
                f"Сеть «{token}»: один из {flags.get('network_size', '?')} аккаунтов с общим "
                f"email-маркером; {row['communities']} сообществ, нет устройств; "
                f"{row['daily_claims']} daily-наград."
            )
        elif klass == "scripted_engagement":
            parts = []
            if row["comments"] >= 200:
                parts.append(
                    f"{row['comments']} комментариев при {row['unique_comments']} уникальных"
                )
            if row["profile_visits"] >= 500:
                parts.append(
                    f"{row['profile_visits']} визитов в {row['profiles_visited']} профилей"
                )
            reason = "Автоматизация: " + ", ".join(parts) + "."
        else:
            reason = (
                f"{row['communities']} сообществ при 0 устройств и уникальном пароле; "
                f"официального веб-клиента нет — вероятно прямой API/скрипт, "
                f"но возможен выход из аккаунта или отключённый push."
            )

        out.append(
            {
                "приоритет": priority,
                "вердикт": VERDICT_RU.get(klass, "?"),
                "рекомендация": SHORT_ACTION_RU.get(klass, ""),
                "уверенность": conf,
                "уверенность_%": conf_pct,
                "риск": risk,
                "bot_score": row["score"],
                "тип": klass,
                "тип_описание": CLASS_DESC_RU.get(klass, ""),
                "uid": uid,
                "никнейм": row.get("nickname"),
                "email": row.get("email"),
                "создан": created,
                "язык": row.get("lang"),
                "email_подтверждён": "да"
                if str(row.get("verification")) == "1"
                else "нет",
                "статус": row.get("status"),
                "баланс_монет": row.get("coins_balance"),
                "сообществ": row.get("communities"),
                "устройств": row.get("device_count"),
                "визитов": row.get("profile_visits"),
                "уникальных_профилей": row.get("profiles_visited"),
                "комментариев": row.get("comments"),
                "уникальных_комментариев": row.get("unique_comments"),
                "блогов": row.get("blogs"),
                "daily_наград": row.get("daily_claims"),
                "лотерей": row.get("lottery_claims"),
                "монет_получено": row.get("coin_amount"),
                "кластер_пароля": row.get("password_cluster"),
                "кластер_устройств_%": row.get("cluster_device_pct"),
                "кластер_ср_сообществ": row.get("cluster_avg_communities"),
                "сеть_email": token,
                "агент_сообществ": agent_self,
                "сеть_связана_с_агентом": net_agents,
                "цели_кластера": targets,
                "сигналы": "; ".join(signals),
                "причина": reason,
                "что_сделать": ACTION_RU.get(klass, ""),
                "в_coin_farmers": "да" if row.get("in_coin_farmers") else "нет",
                "в_beneficiaries": "да" if row.get("in_beneficiaries") else "нет",
            }
        )

    order = {"P1": 0, "P2": 1, "P3": 2}
    class_order = {
        "multi_account_join_farm": 0,
        "email_network_join_farm": 1,
        "fake_member_farm": 2,
        "scripted_engagement": 0,
        "mass_join_watchlist": 0,
    }
    out.sort(
        key=lambda r: (
            order.get(r["приоритет"], 9),
            class_order.get(r["тип"], 9),
            0 if r["сеть_связана_с_агентом"] else 1,
            0 if r["агент_сообществ"] else 1,
            -int(r["bot_score"]),
            -int(r["сообществ"] or 0),
        )
    )
    return out


def _write_decision_csv(path: str, rows: list[dict]) -> None:
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only report of suspected bots and inauthentic accounts."
    )
    parser.add_argument("--uri", help="MongoDB connection string (overrides env)")
    parser.add_argument("--db", help="main database name (overrides env)")
    parser.add_argument(
        "--since-days",
        type=int,
        default=30,
        help="only treat accounts created within N days as 'new' (default 30)",
    )
    parser.add_argument(
        "--skip-content",
        action="store_true",
        help="skip Blogs/Comments scan (disables engagement class)",
    )
    parser.add_argument(
        "--top", type=int, default=40, help="rows to print (default 40)"
    )
    parser.add_argument("--output-dir", default=None, help="report directory")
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

    today_dt = datetime.now(UTC)
    today = today_dt.date()
    cutoff = (today_dt - timedelta(days=args.since_days)).strftime("%Y-%m-%d")
    print(
        f"db={dbname} today(UTC)={today} cutoff={cutoff} content={'off' if args.skip_content else 'on'}"
    )

    db = client[dbname]
    try:
        users, devices, visits, coin, clusters = _collect_identity(db)
        communities = _collect_communities(db)
    except PyMongoError as exc:
        client.close()
        print(f"database read failed: {exc}")
        return 2
    print(
        f"users={len(users)} devices={len(devices)} visitors={len(visits)} "
        f"coin_accounts={len(coin)} communities={len(communities)}"
    )

    if args.skip_content:
        comment_stats, blog_counts = {}, Counter()
    else:
        comment_stats, blog_counts, _, _ = _collect_content(client)
        print(f"comments_authors={len(comment_stats)} blog_authors={len(blog_counts)}")

    rows, context = _classify(
        users,
        devices,
        visits,
        coin,
        clusters,
        comment_stats,
        blog_counts,
        communities,
        cutoff=cutoff,
        include_content=not args.skip_content,
    )

    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    reports_dir = args.output_dir or os.path.join(root, "reports")
    os.makedirs(reports_dir, exist_ok=True)

    coin_farmers = _load_recent_uid_set(reports_dir, "coin_farmers_confirmed_*.csv")
    beneficiaries = _load_recent_uid_set(reports_dir, "beneficiaries_*.csv")
    for row in rows:
        row["in_coin_farmers"] = row["uid"] in coin_farmers
        row["in_beneficiaries"] = row["uid"] in beneficiaries

    stamp = today.strftime("%Y-%m-%d")
    csv_path = os.path.join(reports_dir, f"bots_{stamp}.csv")
    json_path = os.path.join(reports_dir, f"bots_{stamp}.json")
    md_path = os.path.join(reports_dir, f"BOTS_{stamp}.md")
    decision_path = os.path.join(reports_dir, f"bots_decision_{stamp}.csv")

    _write_csv(csv_path, rows)
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(rows, handle, ensure_ascii=False, indent=2)
    decision_rows = _build_decision_rows(rows, users, communities, clusters)
    _write_decision_csv(decision_path, decision_rows)
    _write_markdown(
        md_path,
        rows,
        context,
        dbname=dbname,
        today=str(today),
        cutoff=cutoff,
        coin_farmers=coin_farmers,
        beneficiaries=beneficiaries,
    )

    counts = Counter(r["class"] for r in rows)
    print(
        "bots:",
        ", ".join(f"{k}={v}" for k, v in counts.most_common()),
        f"(total {len(rows)})",
    )
    for cid, info in context["suspicious"].items():
        print(
            f"inflated community {cid} '{info['name']}': "
            f"{info['inactive']}/{info['known']} inactive-new ({info['ratio'] * 100:.0f}%), "
            f"membersCount={info['members_count']}"
        )
    print(f"wrote {csv_path}")
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    print(f"wrote {decision_path}")

    show = rows[: max(args.top, 0)]
    if show:
        print(
            "\nuid                                    class                      conf    score  comm  devices  visits"
        )
        for r in show:
            print(
                f"{str(r['uid'])[:38]:38} {r['class']:26} {r['confidence']:7} "
                f"{r['score']:5} {r['communities']:5} {r['device_count']:8} "
                f"{r['profile_visits']:6}"
            )

    client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
