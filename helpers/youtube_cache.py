"""YouTube for DMs and screening rooms: videos are fetched by the ytdl worker (outside this server, YouTube blocks
datacenter IPs) and cached in the media bucket, so every viewer streams the same mp4 from the media host.

YoutubeCache (global db) = {videoId, status: pending|working|ready|failed, key, url, height, duration, size,
uploadId, parts, requestedAt, workerAt, updatedAt, lastUsed, attempts, error}
"""

import asyncio
import hashlib
import hmac
import re
import time

from boto3 import client

from helpers.config import Config

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
WORKER_KEY_SHA256 = "3d827028e11aedbd5ba5746f7122be7be371c0529c117c9ef77b5de2e7947dad"
PREFIX = "user-uploads/youtube/"
STALE_WORK = (
    15 * 60
)  # a claimed job with no progress for this long goes back to the queue
RETRY_FAILED = 10 * 60  # a failed video can be asked again after this
KEEP_UNUSED = 14 * 24 * 3600  # cached files nobody watched for this long are removed
MAX_PART = 32 * 1024 * 1024
MAX_PARTS = 40  # 40 x 32 MiB, far above a 90-minute 480p video
MAX_ATTEMPTS = 3

_last_cleanup = 0.0


def valid_id(video_id):
    return isinstance(video_id, str) and bool(VIDEO_ID.fullmatch(video_id))


def worker_ok(request):
    key = request.headers.get("x-ytdl-key", "")
    return bool(key) and hmac.compare_digest(
        hashlib.sha256(key.encode()).hexdigest(), WORKER_KEY_SHA256
    )


def table(db):
    return db.get(table="YoutubeCache")


def public(row):
    """What the app gets: {status, url?, resolution?, duration?, message?}."""
    status = (row or {}).get("status", "pending")
    if status == "ready":
        return {
            "status": "ready",
            "url": row["url"],
            "resolution": f"{row.get('height') or 360}p",
            "duration": row.get("duration") or 0,
        }
    if status == "failed":
        return {"status": "failed", "message": row.get("error") or "unavailable"}
    return {"status": "pending"}


async def request_video(db, video_id):
    now = time.time()
    rows = table(db)
    row = await rows.find_one({"videoId": video_id})
    if row and row.get("status") == "ready":
        await rows.update_one({"videoId": video_id}, {"$set": {"lastUsed": now}})
        return public(row)
    if (
        row
        and row.get("status") == "failed"
        and now - row.get("updatedAt", 0) < RETRY_FAILED
    ):
        return public(row)
    if (
        row
        and row.get("status") == "working"
        and now - row.get("workerAt", 0) < STALE_WORK
    ):
        return public(row)
    if row and row.get("status") == "pending":
        return public(row)
    await rows.update_one(
        {"videoId": video_id},
        {
            "$set": {
                "videoId": video_id,
                "status": "pending",
                "requestedAt": now,
                "updatedAt": now,
                "lastUsed": now,
                "attempts": 0
                if not row or row.get("status") == "failed"
                else row.get("attempts", 0),
            },
            "$unset": {"error": "", "uploadId": "", "parts": ""},
        },
        upsert=True,
    )
    return {"status": "pending"}


async def claim(db):
    now = time.time()
    rows = table(db)
    # jobs a worker took and abandoned go back to the queue (or fail after a few tries)
    await rows.update_many(
        {
            "status": "working",
            "workerAt": {"$lt": now - STALE_WORK},
            "attempts": {"$gte": MAX_ATTEMPTS},
        },
        {"$set": {"status": "failed", "error": "timeout", "updatedAt": now}},
    )
    await rows.update_many(
        {"status": "working", "workerAt": {"$lt": now - STALE_WORK}},
        {"$set": {"status": "pending"}},
    )
    row = await rows.find_one_and_update(
        {"status": "pending"},
        {
            "$set": {"status": "working", "workerAt": now, "updatedAt": now},
            "$inc": {"attempts": 1},
        },
        sort=[("requestedAt", 1)],
    )
    return row["videoId"] if row else None


def _s3():
    return client(
        Config.S3_SERVICE_NAME,
        aws_access_key_id=Config.S3_ACCESS_KEY,
        aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
        endpoint_url=Config.S3_ENDPOINT_URL,
    )


async def _working(db, video_id):
    row = await table(db).find_one({"videoId": video_id})
    if not row or row.get("status") != "working":
        raise LookupError("not claimed")
    return row


async def start_upload(db, video_id, height):
    await _working(db, video_id)
    key = f"{PREFIX}{video_id}-{height}p.mp4"
    upload = await asyncio.to_thread(
        _s3().create_multipart_upload,
        Bucket=Config.S3_BUCKET_NAME,
        Key=key,
        ContentType="video/mp4",
    )
    await table(db).update_one(
        {"videoId": video_id},
        {
            "$set": {
                "key": key,
                "height": height,
                "uploadId": upload["UploadId"],
                "parts": [],
                "workerAt": time.time(),
            }
        },
    )


async def upload_part(db, video_id, number, body):
    row = await _working(db, video_id)
    if (
        not row.get("uploadId")
        or not 1 <= number <= MAX_PARTS
        or not body
        or len(body) > MAX_PART
    ):
        raise ValueError("part")
    if number == 1 and body[4:8] != b"ftyp":
        raise ValueError("not an mp4")
    part = await asyncio.to_thread(
        _s3().upload_part,
        Bucket=Config.S3_BUCKET_NAME,
        Key=row["key"],
        UploadId=row["uploadId"],
        PartNumber=number,
        Body=body,
    )
    parts = [p for p in row.get("parts") or [] if p["PartNumber"] != number] + [
        {"PartNumber": number, "ETag": part["ETag"], "Size": len(body)}
    ]
    await table(db).update_one(
        {"videoId": video_id}, {"$set": {"parts": parts, "workerAt": time.time()}}
    )


async def finish_upload(db, video_id, duration):
    row = await _working(db, video_id)
    parts = sorted(row.get("parts") or [], key=lambda p: p["PartNumber"])
    if not parts or [p["PartNumber"] for p in parts] != list(range(1, len(parts) + 1)):
        raise ValueError("parts")
    await asyncio.to_thread(
        _s3().complete_multipart_upload,
        Bucket=Config.S3_BUCKET_NAME,
        Key=row["key"],
        UploadId=row["uploadId"],
        MultipartUpload={
            "Parts": [{"PartNumber": p["PartNumber"], "ETag": p["ETag"]} for p in parts]
        },
    )
    now = time.time()
    await table(db).update_one(
        {"videoId": video_id},
        {
            "$set": {
                "status": "ready",
                "url": Config.MEDIA_BASE_URL + row["key"],
                "duration": duration,
                "size": sum(p["Size"] for p in parts),
                "updatedAt": now,
                "lastUsed": now,
            },
            "$unset": {"uploadId": "", "parts": "", "error": ""},
        },
    )


async def fail(db, video_id, message):
    row = await table(db).find_one({"videoId": video_id})
    if not row:
        return
    if row.get("uploadId"):
        try:
            await asyncio.to_thread(
                _s3().abort_multipart_upload,
                Bucket=Config.S3_BUCKET_NAME,
                Key=row["key"],
                UploadId=row["uploadId"],
            )
        except Exception:
            pass
    await table(db).update_one(
        {"videoId": video_id},
        {
            "$set": {
                "status": "failed",
                "error": str(message or "unavailable")[:120],
                "updatedAt": time.time(),
            },
            "$unset": {"uploadId": "", "parts": ""},
        },
    )


async def cleanup(db, force=False):
    """Hourly: drop cached files nobody watched for two weeks."""
    global _last_cleanup
    now = time.time()
    if not force and now - _last_cleanup < 3600:
        return 0
    _last_cleanup = now
    removed = 0
    async for row in table(db).find(
        {"status": "ready", "lastUsed": {"$lt": now - KEEP_UNUSED}}
    ):
        try:
            await asyncio.to_thread(
                _s3().delete_object, Bucket=Config.S3_BUCKET_NAME, Key=row["key"]
            )
        except Exception:
            continue
        await table(db).delete_one({"_id": row["_id"], "status": "ready"})
        removed += 1
    return removed
