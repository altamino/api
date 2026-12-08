"""Authenticated private photo/video view-once messages for the original AltAmino APK."""

import base64
from time import time
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pymongo.errors import DuplicateKeyError

from helpers import view_once as private
from helpers.adminWS import send_ws_message
from helpers.community_access import is_member
from helpers.constraint_decorator import not_banned
from helpers.database.mongo import Database
from helpers.decorators.bbnonsfw import ModerationUnavailable, bbnonsfw_manual_check
from helpers.decorators.strikecheck import strike_check
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.decorators.validauth import validauth_required
from helpers.fan_access import can_use_fans_chat
from helpers.routers.cachable import CachableRoute
from objects import Base, Chat, Errors

view_once = APIRouter(route_class=CachableRoute)


def answer(payload=None, status=200, message="OK"):
    result = Base.Answer(
        payload or {},
        api_status_code=0 if status == 200 else status,
        api_message=message,
        html_status_code=status,
    )
    result.headers["Cache-Control"] = "no-store, private, max-age=0"
    result.headers["Pragma"] = "no-cache"
    result.headers["X-Content-Type-Options"] = "nosniff"
    return result


async def authorized_chat(db, ndc_id, chat_id, uid, sending=False):
    account = await db.get(table="Users").find_one({"id": uid}, {"status": 1})
    if (
        not account
        or account.get("status", 0) in (9, 10)
        or not await is_member(db, ndc_id, uid)
    ):
        return None
    chat = await db.get(f"x{ndc_id}", "Chats").find_one({"id": chat_id})
    if not chat or uid not in (chat.get("memberList") or []):
        return None
    if (
        sending
        and chat.get("isViewMode")
        and uid not in [chat.get("hostId")] + (chat.get("cohostsIds") or [])
    ):
        return None
    if not await can_use_fans_chat(db, ndc_id, chat, uid):
        return None
    return chat


async def accessible_record(db, ndc_id, identifier, uid, include_blob=False):
    table = db.get(table=private.COLLECTION)
    row = await table.find_one(
        dict(private.active_query(), _id=identifier, ndcId=ndc_id, ready=True),
        None if include_blob else {"blob": 0},
    )
    if not row or (uid != row["sender"] and uid not in row["recipients"]):
        return None
    if not await authorized_chat(db, ndc_id, row["threadId"], uid):
        return None
    message = await db.get(f"x{ndc_id}", f"_Chat:{row['threadId']}").find_one(
        {"messageId": row["messageId"], "messageType": {"$ne": 100}}
    )
    if not message or message.get("messageType", 0) >= 100:
        return None
    return row


async def deliver(db, ndc_id, row, chat):
    message = await db.get(f"x{ndc_id}", f"_Chat:{row['threadId']}").find_one(
        {"messageId": row["messageId"]}
    )
    dto = await Chat.LongMessage(
        message,
        row["threadId"],
        db.get(f"x{ndc_id}", "Users"),
        ndcId=ndc_id,
        global_user=db.get(table="Users"),
    )
    from helpers.profile_badges import project_payload

    await project_payload(db, dto)
    # Regular message event provides immediate insertion in existing original clients.
    await send_ws_message(
        {
            "t": 1000,
            "o": {
                "ndcId": ndc_id,
                "chatMessage": dto,
                "alertOption": 1,
                "membershipStatus": 1,
            },
        },
        chat.get("memberList") or [],
    )
    return dto


@view_once.post("/g/s/chat/thread/{chatId}/view-once")
@view_once.post("/x{ndcId}/s/chat/thread/{chatId}/view-once")
@turtlelimiter(limit=3, period=TurtleTime.second, tag="send-view-once")
@validauth_required
@strike_check
@not_banned()
async def upload(request: Request, chatId: str, ndcId: int = 0):
    uid = request.state.session["uid"]
    try:
        length = int(request.headers.get("content-length", "0"))
        if length <= 0 or length > private.MAX_JSON_BYTES:
            return answer(status=413, message="Limit: photos 4 MB, videos 6 MB")
        data = request.state.json_body
        caption, reply_id = private.decode_metadata(data)
        blob, mime, video = private.decode_media(data)
        ref = data.get("clientRefId")
        if (
            not isinstance(ref, int)
            or isinstance(ref, bool)
            or ref <= 0
            or ref > 2147483647
        ):
            raise ValueError("Invalid clientRefId")
    except (ValueError, TypeError):
        return answer(
            status=400, message="Invalid media. Limit: photos 4 MB, videos 6 MB"
        )
    db = await Database().init()
    try:
        chat = await authorized_chat(db, ndcId, chatId, uid, sending=True)
        if not chat:
            return Errors.NotEnoughRights(lang=request.state.lang)
        if not video:
            try:
                if await bbnonsfw_manual_check(blob):
                    return Errors.NSFWContent(lang=request.state.lang)
            except ModerationUnavailable:
                return answer(
                    status=503, message="Media validation unavailable; retry later"
                )
        recipients = sorted(set(chat.get("memberList") or []) - {uid})
        if not recipients:
            return answer(status=400, message="This chat has no recipient")
        table = db.get(table=private.COLLECTION)
        await private.indexes(table)
        await private.expire(table)
        identity = {
            "ndcId": ndcId,
            "threadId": chatId,
            "sender": uid,
            "clientRefId": ref,
        }
        row = await table.find_one(identity)
        if row:
            if not row.get("ready"):
                return answer(
                    status=409, message="Upload is being finalized; retry shortly"
                )
            dto = await deliver(db, ndcId, row, chat)
            return answer(
                {
                    "message": dto,
                    "viewOnceId": row["_id"],
                    "metadataVersion": private.METADATA_VERSION,
                }
            )
        history = db.get(f"x{ndcId}", f"_Chat:{chatId}")
        if not await private.valid_reply(history, reply_id):
            return answer(status=400, message="Reply message unavailable in this chat")
        identifier, message_id = str(uuid4()), str(uuid4())
        created = private.now()
        row = dict(
            identity,
            _id=identifier,
            messageId=message_id,
            blob=blob,
            mimeType=mime,
            video=video,
            recipients=recipients,
            openedBy=[],
            leases={},
            ready=False,
            createdAt=created,
        )
        try:
            await table.insert_one(row)
        except DuplicateKeyError:
            return answer(
                status=409, message="Upload is being finalized; retry shortly"
            )
        placeholder = {
            "pt": "Vídeo de visualização única"
            if video
            else "Foto de visualização única",
            "es": "Vídeo de una sola visualización"
            if video
            else "Foto de una sola visualización",
            "fr": "Vidéo à vue unique" if video else "Photo à vue unique",
        }.get(
            str(request.state.lang)[:2],
            "View-once video" if video else "View-once photo",
        )
        message = {
            "messageId": message_id,
            "authorId": uid,
            "messageType": 0,
            "clientRefId": ref,
            "content": caption or placeholder,
            "mediaType": 0,
            "mediaValue": None,
            "createdTime": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "timestamp": int(time() * 1000),
            "extensions": {
                "viewOnce": {
                    "id": identifier,
                    "video": video,
                    "version": private.METADATA_VERSION,
                    "hasCaption": bool(caption),
                }
            },
        }
        if reply_id is not None:
            message["extensions"]["replyMessageId"] = reply_id
        try:
            await db.get(f"x{ndcId}", f"_Chat:{chatId}").insert_one(message)
            await table.update_one({"_id": identifier}, {"$set": {"ready": True}})
        except Exception:
            await table.delete_one({"_id": identifier})
            raise
        await db.get(f"x{ndcId}", "Chats").update_one(
            {"id": chatId},
            {
                "$set": {
                    "lastMessageId": message_id,
                    "lastMessageTimestamp": message["timestamp"],
                    f"lastReadedList.{uid}": message["createdTime"],
                }
            },
        )
        dto = await deliver(db, ndcId, row, chat)
        return answer(
            {
                "message": dto,
                "viewOnceId": identifier,
                "metadataVersion": private.METADATA_VERSION,
            }
        )
    finally:
        db.close()


@view_once.get("/g/s/chat/view-once/{identifier}")
@view_once.get("/x{ndcId}/s/chat/view-once/{identifier}")
@validauth_required
@not_banned()
async def state(request: Request, identifier: str, ndcId: int = 0):
    db = await Database().init()
    try:
        row = await accessible_record(
            db, ndcId, identifier, request.state.session["uid"]
        )
        return (
            answer(private.public_state(row, request.state.session["uid"]))
            if row
            else answer(status=410, message="Media unavailable or expired")
        )
    finally:
        db.close()


@view_once.get("/g/s/chat/view-once/{identifier}/preview")
@view_once.get("/x{ndcId}/s/chat/view-once/{identifier}/preview")
@validauth_required
@not_banned()
async def preview(request: Request, identifier: str, ndcId: int = 0):
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        row = await accessible_record(db, ndcId, identifier, uid)
        if not row or uid != row["sender"]:
            return answer(status=410, message="Preview unavailable")
        row = await private.sender_preview(
            db.get(table=private.COLLECTION), identifier, uid
        )
        if not row:
            return answer(status=410, message="Media already opened")
        return answer(
            {
                "viewOnceId": identifier,
                "video": row["video"],
                "sender": True,
                "canPreview": True,
                "mimeType": row["mimeType"],
                "media": base64.b64encode(row["blob"]).decode("ascii"),
            }
        )
    finally:
        db.close()


@view_once.post("/g/s/chat/view-once/{identifier}/open")
@view_once.post("/x{ndcId}/s/chat/view-once/{identifier}/open")
@validauth_required
@not_banned()
async def open_media(request: Request, identifier: str, ndcId: int = 0):
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        row = await accessible_record(db, ndcId, identifier, uid)
        if not row or uid == row["sender"]:
            return answer(status=410, message="Media unavailable or already opened")
        row, token = await private.claim(
            db.get(table=private.COLLECTION),
            identifier,
            uid,
            private.session_fingerprint(request),
        )
        if not row:
            return answer(status=410, message="Media unavailable or already opened")
        # Bounded bytes support original-APK in-memory MediaDataSource playback without disk/cache.
        return answer(
            {
                "viewOnceId": identifier,
                "video": row["video"],
                "opened": True,
                "mimeType": row["mimeType"],
                "media": base64.b64encode(row["blob"]).decode("ascii"),
                "lease": token if row["video"] else None,
                "leaseSeconds": private.LEASE_SECONDS,
            }
        )
    finally:
        db.close()


@view_once.get("/g/s/chat/view-once/{identifier}/stream")
@view_once.get("/x{ndcId}/s/chat/view-once/{identifier}/stream")
@validauth_required
@not_banned()
async def stream(request: Request, identifier: str, ndcId: int = 0):
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        row = await accessible_record(db, ndcId, identifier, uid, include_blob=True)
        if (
            not row
            or not row["video"]
            or not private.valid_lease(
                row,
                uid,
                private.session_fingerprint(request),
                request.headers.get("X-View-Once-Lease"),
            )
        ):
            return answer(status=410, message="Playback session expired")
        size = len(row["blob"])
        headers = {
            "Cache-Control": "no-store, private, max-age=0",
            "Pragma": "no-cache",
            "Accept-Ranges": "bytes",
            "X-Content-Type-Options": "nosniff",
        }
        try:
            start, end, partial = private.byte_range(request.headers.get("range"), size)
        except ValueError:
            return Response(
                status_code=416,
                headers=dict(headers, **{"Content-Range": f"bytes */{size}"}),
            )
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return Response(
            bytes(row["blob"][start : end + 1]),
            status_code=206 if partial else 200,
            media_type=row["mimeType"],
            headers=headers,
        )
    finally:
        db.close()
