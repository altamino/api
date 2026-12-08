"""Bounded, staff-only duplicate-avatar review; never an account identity verdict."""

import asyncio
import hashlib
import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from time import time
from urllib.parse import urlsplit

from boto3 import client
from botocore.config import Config as S3Config
from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder

from helpers.config import Config
from helpers.database.mongo import Database
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors
from routers.altteam import COIN_ROLES, _staff
from routers.altteam import _audit_event as _audit

router = APIRouter(route_class=CachableRoute)
log = logging.getLogger(__name__)
INTERVAL = 300
BATCH = 80
MAX_BYTES = 2 * 1024 * 1024
MAX_ACCOUNTS = 20000
MAX_GROUPS = 100
MAX_MEMBERS = 20
KEY = re.compile(r"[A-Za-z0-9]{64}\.(?:jpe?g|png|gif|webp|bmp|heic)", re.I)


def object_key(url):
    if not isinstance(url, str) or len(url) > 500:
        return None
    try:
        base, u = urlsplit(Config.MEDIA_BASE_URL), urlsplit(url)
        if u.scheme != base.scheme or u.netloc != base.netloc or u.query or u.fragment:
            return None
        prefix = base.path.rstrip("/") + "/"
        if not u.path.startswith(prefix):
            return None
        key = u.path[len(prefix) :]
        folder = Config.S3_IMAGES_FOLDER
        name = key[len(folder) :] if key.startswith(folder) else key
        return key if KEY.fullmatch(name) else None
    except ValueError:
        return None


def hash_object(s3, key):
    response = s3.get_object(Bucket=Config.S3_BUCKET_NAME, Key=key)
    body = response["Body"]
    try:
        if response.get("ContentLength", MAX_BYTES + 1) > MAX_BYTES:
            return None
        data = body.read(MAX_BYTES + 1)
        return hashlib.sha256(data).hexdigest() if 0 < len(data) <= MAX_BYTES else None
    finally:
        body.close()


def created(row):
    try:
        return datetime.fromisoformat(
            str(row.get("createdTime")).replace("Z", "+00:00")
        ).astimezone(UTC)
    except (ValueError, TypeError):
        return None


def make_groups(rows, hashes, now):
    groups = defaultdict(list)
    for row in rows:
        key = row["_avatarKey"]
        groups[("sha256:" + hashes[key]) if hashes.get(key) else ("url:" + key)].append(
            row
        )
    result = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        times = sorted(t for r in members if (t := created(r)) is not None)
        left = peak = 0
        for right, stamp in enumerate(times):
            while stamp - times[left] > timedelta(hours=1):
                left += 1
            peak = max(peak, right - left + 1)
        recent = sum(t >= now - timedelta(days=7) for t in times)
        names = len({str(r.get("nickname") or "").casefold() for r in members})
        distinct_files = len({r["_avatarKey"] for r in members})
        # Duplicate images are common. Prioritize rapid registrations, not identity assumptions.
        priority = (
            "review_first"
            if peak >= 3 and recent >= 3 and names >= 2
            else "review"
            if len(members) >= 3
            else "shared_avatar"
        )
        result.append(
            {
                "groupId": hashlib.sha256(key.encode()).hexdigest()[:24],
                "signal": "identical_file" if distinct_files > 1 else "same_avatar_url",
                "priority": priority,
                "accountCount": len(members),
                "distinctNames": names,
                "recentRegistrations7d": recent,
                "peakRegistrations1h": peak,
                "distinctUploads": distinct_files,
                "members": [
                    {
                        "uid": r["id"],
                        "nickname": r.get("nickname"),
                        "icon": r.get("icon"),
                        "createdTime": r.get("createdTime"),
                    }
                    for r in members[:MAX_MEMBERS]
                ],
            }
        )
    rank = {"review_first": 2, "review": 1, "shared_avatar": 0}
    result.sort(
        key=lambda g: (
            rank[g["priority"]],
            g["recentRegistrations7d"],
            g["peakRegistrations1h"],
            g["accountCount"],
        ),
        reverse=True,
    )
    return result


async def scan_once(db, hash_budget=BATCH):
    now = datetime.now(UTC)
    users = db.get(table="Users")
    # Latest first; no private data, community profiles or remote HTTP fetches.
    rows = (
        await users.find(
            {"status": 0, "icon": {"$type": "string"}},
            {"_id": 0, "id": 1, "nickname": 1, "icon": 1, "createdTime": 1},
        )
        .sort("createdTime", -1)
        .limit(MAX_ACCOUNTS)
        .to_list(MAX_ACCOUNTS)
    )
    scanned = len(rows)
    rows = [
        dict(r, _avatarKey=k)
        for r in rows
        if isinstance(r.get("id"), str) and (k := object_key(r.get("icon")))
    ]
    keys = list(dict.fromkeys(r["_avatarKey"] for r in rows))
    cache = db.get(table="AvatarReviewHashes")
    hashes = {}
    attempted = set()
    async for r in cache.find({"expiresAt": {"$gt": now}}, {"_id": 1, "hash": 1}):
        attempted.add(r["_id"])
        if r.get("hash"):
            hashes[r["_id"]] = r["hash"]
    pending = [k for k in keys if k not in attempted][:hash_budget]
    if pending:
        s3 = client(
            Config.S3_SERVICE_NAME,
            aws_access_key_id=Config.S3_ACCESS_KEY,
            aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
            endpoint_url=Config.S3_ENDPOINT_URL,
            config=S3Config(
                connect_timeout=3, read_timeout=5, retries={"max_attempts": 0}
            ),
        )
        try:
            for k in pending:
                try:
                    digest = await asyncio.to_thread(hash_object, s3, k)
                    expiry = now + timedelta(days=30 if digest else 1)
                    await cache.replace_one(
                        {"_id": k},
                        {"_id": k, "hash": digest, "expiresAt": expiry},
                        upsert=True,
                    )
                    attempted.add(k)
                    if digest:
                        hashes[k] = digest
                except Exception as e:
                    # A missing object must not block the rest; retry later. Never log URLs or content.
                    await cache.replace_one(
                        {"_id": k},
                        {"_id": k, "hash": None, "expiresAt": now + timedelta(hours=6)},
                        upsert=True,
                    )
                    attempted.add(k)
                    log.debug("Avatar review object unavailable: %s", type(e).__name__)
                await asyncio.sleep(0.35)
        finally:
            s3.close()
    groups = make_groups(rows, hashes, now)
    result = {
        "updatedAt": now.isoformat(),
        "accountsScanned": scanned,
        "eligibleAccounts": len(rows),
        "uniqueAvatars": len(keys),
        "hashedAvatars": sum(k in hashes for k in keys),
        "pendingAvatars": sum(k not in attempted for k in keys),
        "scanCapped": scanned == MAX_ACCOUNTS,
        "groupCount": len(groups),
        "flaggedAccounts": sum(g["accountCount"] for g in groups),
        "priorityGroups": sum(g["priority"] == "review_first" for g in groups),
        "groups": groups[:MAX_GROUPS],
        "automaticActions": False,
        "scope": "global_profiles_exact_image_only",
    }
    await db.get(table="AvatarReviewReports").replace_one(
        {"_id": "latest"}, {"_id": "latest", **result}, upsert=True
    )
    return result


async def avatar_review_loop():
    await asyncio.sleep(15)
    while True:
        try:
            db = await Database().init()
            await db.get(table="AvatarReviewHashes").create_index(
                "expiresAt", expireAfterSeconds=0
            )
            result = await scan_once(db)
            log.info(
                "Avatar review: scanned=%s groups=%s hashed=%s pending=%s",
                result["accountsScanned"],
                result["groupCount"],
                result["hashedAvatars"],
                result["pendingAvatars"],
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning("Avatar review scan failed: %s", type(error).__name__)
        await asyncio.sleep(INTERVAL)


@router.get("/g/s/altteam/abuse/duplicate-avatars")
async def duplicate_avatars(request: Request):
    start = time()
    db = await Database().init()
    actor, error = await _staff(request, db, COIN_ROLES)
    if error is not None:
        return error
    if not await db.get(table="Users").find_one(
        {"id": actor, "status": 0, "banned": {"$ne": True}}, {"_id": 1}
    ):
        return Errors.NotEnoughRights(time() - start, lang=request.state.lang)
    result = await db.get(table="AvatarReviewReports").find_one(
        {"_id": "latest"}, {"_id": 0}
    )
    await _audit(
        db,
        actor,
        "duplicate_avatar_review",
        groupCount=(result or {}).get("groupCount", 0),
    )
    response = Base.Answer(
        {
            "report": jsonable_encoder(result),
            "status": "ready" if result else "initializing",
        },
        spent_time=time() - start,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


# Targeted account review based on existing first-party registration records.
# Client supplied IDs are not hardware attestation; shared devices are possible.
# Do not expose raw identifiers, push tokens, network addresses or emails.
MAX_INSTALLATIONS = 12
MAX_DEVICE_ROWS = 100
MAX_SHARED_ACCOUNTS = 20
MAX_CANDIDATES = 50


async def installation_matches(devices, uid):
    from helpers.processors.device import DeviceProcessor

    own = (
        await devices.find(
            {"uid": uid, "deviceId": {"$type": "string"}}, {"_id": 0, "deviceId": 1}
        )
        .limit(MAX_DEVICE_ROWS + 1)
        .to_list(MAX_DEVICE_ROWS + 1)
    )
    ids = set()
    for row in own:
        value = row.get("deviceId")
        try:
            if (
                isinstance(value, str)
                and 16 <= len(value) <= 256
                and DeviceProcessor.Validate(value)
            ):
                ids.add(value)
        except (ValueError, TypeError, IndexError):
            continue
    partial = len(own) > MAX_DEVICE_ROWS or len(ids) > MAX_INSTALLATIONS
    matches = defaultdict(int)
    omitted = 0
    for value in sorted(ids)[:MAX_INSTALLATIONS]:
        rows = (
            await devices.find(
                {"deviceId": value, "uid": {"$type": "string"}}, {"_id": 0, "uid": 1}
            )
            .limit(MAX_DEVICE_ROWS + 1)
            .to_list(MAX_DEVICE_ROWS + 1)
        )
        accounts = {r["uid"] for r in rows if r.get("uid")}
        if len(rows) > MAX_DEVICE_ROWS or len(accounts) > MAX_SHARED_ACCOUNTS:
            omitted += 1
            continue
        for other in accounts - {uid}:
            matches[other] += 1
    return matches, min(len(ids), MAX_INSTALLATIONS), partial or bool(omitted), omitted


@router.get("/g/s/altteam/abuse/account-links")
async def account_links(request: Request, target: str = ""):
    start = time()
    db = await Database().init()
    try:
        actor, error = await _staff(request, db, COIN_ROLES)
        if error is not None:
            return error
        users = db.get(table="Users")
        if not await users.find_one(
            {"id": actor, "status": 0, "banned": {"$ne": True}}, {"_id": 1}
        ):
            return Errors.NotEnoughRights(time() - start, lang=request.state.lang)
        target = target.strip().removeprefix("@")
        if not 1 <= len(target) <= 128:
            return Errors.InvalidRequest(time() - start, lang=request.state.lang)
        projection = {
            "_id": 0,
            "id": 1,
            "aminoId": 1,
            "nickname": 1,
            "icon": 1,
            "status": 1,
            "createdTime": 1,
        }
        subject = await users.find_one(
            {"$or": [{"id": target}, {"aminoId": target}]}, projection
        )
        if subject is None and target.lower() != target:
            subject = await users.find_one({"aminoId": target.lower()}, projection)
        if subject is None:
            await _audit(db, actor, "account_link_review_not_found")
            return Base.Answer(
                {"found": False, "candidates": []}, spent_time=time() - start
            )
        uid = subject["id"]
        matches, checked, partial, omitted = await installation_matches(
            db.get(table="Devices"), uid
        )
        ranked = sorted(matches, key=lambda u: (-matches[u], u))
        partial = partial or len(ranked) > MAX_CANDIDATES
        ids = ranked[:MAX_CANDIDATES]
        rows = (
            {r["id"]: r async for r in users.find({"id": {"$in": ids}}, projection)}
            if ids
            else {}
        )

        def public(row):
            return {
                "uid": row["id"],
                "aminoId": row.get("aminoId"),
                "nickname": row.get("nickname"),
                "icon": row.get("icon"),
                "status": row.get("status", 0),
                "createdTime": row.get("createdTime"),
            }

        candidates = []
        avatar = object_key(subject.get("icon"))
        for other in ids:
            row = rows.get(other)
            if not row:
                continue
            same_avatar = bool(avatar and avatar == object_key(row.get("icon")))
            candidates.append(
                {
                    **public(row),
                    "sharedInstallationCount": matches[other],
                    "sameAvatar": same_avatar,
                    "evidence": "shared_registered_identifier",
                    "priority": "corroborated"
                    if same_avatar or matches[other] > 1
                    else "review",
                }
            )
        candidates.sort(
            key=lambda c: (
                c["priority"] != "corroborated",
                -c["sharedInstallationCount"],
                c["uid"],
            )
        )
        await _audit(
            db,
            actor,
            "account_link_review",
            target=uid,
            candidateCount=len(candidates),
            partial=partial,
        )
        response = Base.Answer(
            jsonable_encoder(
                {
                    "found": True,
                    "subject": public(subject),
                    "candidates": candidates,
                    "installationsChecked": checked,
                    "partial": partial,
                    "omittedSharedIdentifiers": omitted,
                    "automaticActions": False,
                    "scope": "existing_device_registrations_only",
                }
            ),
            spent_time=time() - start,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    finally:
        db.close()
