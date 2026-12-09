"""Bounded Mongo outbox with Redis only as a wake-up; delivery is at least once at the socket, REST keeps history."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from bson import BSON
from pymongo import UpdateOne

# keep member docs small; large events once pinned Mongo CPU (~880MB)
MAX_EVENTS = 32
MAX_EVENT_BYTES = 16384
RETENTION = timedelta(days=3)


def is_durable(message, kind):
    if (
        not isinstance(message, dict)
        or len(BSON.encode({"message": message})) > MAX_EVENT_BYTES
    ):
        return False
    if kind in (101, 120, 125):
        return True
    chat = (
        message.get("o", {}).get("chatMessage", {}) if isinstance(message, dict) else {}
    )
    return (
        kind == 0
        and message.get("t") == 1000
        and chat.get("type") in (0, 2, 3, 100, 200)
    )


async def enqueue(database, message, targets, kind=0):
    now = datetime.now(UTC)
    seq = {"$add": [{"$ifNull": ["$sequence", 0]}, 1]}
    targets = list(
        dict.fromkeys(uid for uid in targets if isinstance(uid, str) and uid)
    )
    if not targets:
        return
    event = {"seq": seq, "createdAt": {"$literal": now}}
    command = {"message": message, "type": kind}
    if len(targets) > 1 and os.getenv("WS_SHARED_OUTBOX", "0") == "1":
        ref = uuid4().hex
        # persist the shared payload before recipients reference it
        await database["WsSharedEvents"].insert_one(
            {
                "_id": ref,
                "command": command,
                "expiresAt": now + RETENTION + timedelta(hours=1),
            }
        )
        event["eventRef"] = {"$literal": ref}
    else:
        event["command"] = {"$literal": command}
    pending = []
    for uid in dict.fromkeys(targets):
        if not isinstance(uid, str) or not uid:
            continue
        pending.append(
            UpdateOne(
                {"_id": uid},
                [
                    {
                        "$set": {
                            "epoch": {
                                "$ifNull": ["$epoch", {"$literal": str(uuid4())}]
                            },
                            "sequence": seq,
                            "events": {
                                "$slice": [
                                    {
                                        "$concatArrays": [
                                            {"$ifNull": ["$events", []]},
                                            [event],
                                        ]
                                    },
                                    -MAX_EVENTS,
                                ]
                            },
                            "expiresAt": {"$literal": now + RETENTION},
                        }
                    }
                ],
                upsert=True,
            )
        )
        if len(pending) >= 128:
            await database["WsOutbox"].bulk_write(pending, ordered=False)
            pending = []
    if pending:
        await database["WsOutbox"].bulk_write(pending, ordered=False)


async def load_after(database, uid, cursor, epoch=None):
    cutoff = datetime.now(UTC) - RETENTION
    after = (
        cursor
        if epoch is None
        else {"$cond": [{"$eq": ["$epoch", {"$literal": epoch}]}, cursor, 0]}
    )
    row = await database["WsOutbox"].find_one(
        {"_id": uid},
        {
            "sequence": 1,
            "epoch": 1,
            "events": {
                "$filter": {
                    "input": "$events",
                    "as": "e",
                    "cond": {
                        "$and": [
                            {"$gt": ["$$e.seq", after]},
                            {"$gte": ["$$e.createdAt", cutoff]},
                        ]
                    },
                }
            },
        },
    )
    if not row:
        return {}
    events = row.get("events", [])
    refs = list(dict.fromkeys(e["eventRef"] for e in events if "eventRef" in e))
    if refs:
        payloads = {
            p["_id"]: p["command"]
            async for p in database["WsSharedEvents"].find(
                {"_id": {"$in": refs}}, {"command": 1}
            )
        }
        for e in events:
            if "eventRef" in e:
                if e["eventRef"] not in payloads:
                    # never ack an event that failed to load
                    raise RuntimeError("Shared delivery event unavailable")
                e["command"] = payloads[e["eventRef"]]
    return row


async def acknowledge(database, key, sequence, epoch):
    await database["WsDeliveryCursors"].update_one(
        {"_id": key},
        [
            {
                "$set": {
                    "sequence": {
                        "$cond": [
                            {"$eq": ["$epoch", {"$literal": epoch}]},
                            {"$max": [{"$ifNull": ["$sequence", 0]}, sequence]},
                            sequence,
                        ]
                    },
                    "epoch": {"$literal": epoch},
                    "expiresAt": {"$literal": datetime.now(UTC) + RETENTION},
                }
            }
        ],
        upsert=True,
    )
