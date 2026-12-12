from time import time as timestamp

from fastapi import APIRouter, Request
from pymongo import DESCENDING

from helpers.database.mongo import Database
from helpers.functions import calculate_page_tokens, parse_page_token
from helpers.notification_contract import notification_dto
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors, User
from objects.user import get_level

notification_methods = APIRouter()
notification_methods.route_class = CachableRoute


@notification_methods.get("/g/s/notification")
@notification_methods.get("/x{ndcId}/s/notification")
async def get_notifications(
    request: Request,
    ndcId: int = 0,
    pagingType: str | None = None,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Notifications")

    docs = [
        item
        async for item in table.find({"uid": trigger_uid})
        .skip(start)
        .limit(size)
        .sort("createdTime", DESCENDING)
    ]

    author_table = db.get(f"x{ndcId}", "Users")
    g_table = db.get(table="Users")

    notification_list = []
    author_ids = list(
        {
            doc["authorUid"]
            for doc in docs
            if isinstance(doc.get("authorUid"), str) and doc["authorUid"]
        }
    )
    scoped_rows, global_rows = {}, {}
    if author_ids:
        async for row in author_table.find({"id": {"$in": author_ids}}):
            scoped_rows.setdefault(row.get("id"), row)
        async for row in g_table.find({"id": {"$in": author_ids}}):
            global_rows.setdefault(row.get("id"), row)
    for doc in docs:
        author_uid = doc.get("authorUid")
        scoped_row = scoped_rows.get(author_uid)
        global_row = global_rows.get(author_uid)
        # a departed member still has a global identity
        author_row = dict(global_row or {}) | dict(scoped_row or {})

        author_profile = None
        if author_row:
            global_row = global_rows.get(author_uid)
            if global_row:
                author_row["tagList"] = list(
                    set(global_row.get("tagList", []) + author_row.get("tagList", []))
                )
                author_row["isPaidSubscriber"] = global_row.get(
                    "isPaidSubscriber", False
                )
                if "isTeamMember" in global_row:
                    author_row["isTeamMember"] = global_row["isTeamMember"]
                if "isVerified" in global_row:
                    author_row["isVerified"] = global_row["isVerified"]
                if global_row.get("status", 0) in [9, 10]:
                    author_row["status"] = global_row["status"]

            author_profile = User.GetUserInfo(
                author_row,
                triggerUserId=trigger_uid,
                extensions=author_row.get("extensions") or {},
                ndcId=ndcId,
            )

        notification_list.append(notification_dto(doc, ndcId, author_profile))

    db.close()
    return Base.Answer(
        {
            "notificationList": notification_list,
            "paging": calculate_page_tokens(start, size, docs),
        },
        spent_time=timestamp() - t1,
    )


@notification_methods.get("/g/s/notice")
@notification_methods.get("/x{ndcId}/s/notice")
async def get_notices(
    request: Request,
    ndcId: int = 0,
    type: str | None = None,
    status: str | None = None,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    from helpers.community_access import page
    from helpers.functions import str2b85

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = request.state.session["uid"]
    start, size = page(start, size, pageToken)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Notices")
        users = db.get(f"x{ndcId}", "Users")
        query = {
            "$or": [{"targetUid": uid}, {"targetUid": {"$exists": False}, "uid": uid}]
        }
        if type == "management":
            from routers.communities import _kindred_source

            if ndcId and await _kindred_source(db, ndcId, uid, write=True):
                query = {"kind": "acm-role-invitation-v1"}
            else:
                query["kind"] = "acm-role-invitation-v1"
        if status is not None:
            status_map = {
                "pending": 1,
                "accepted": 2,
                "approved": 2,
                "declined": 3,
                "rejected": 3,
                "0": 0,
                "1": 1,
                "2": 2,
                "3": 3,
            }
            if status not in status_map:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            query["status"] = status_map[status]
        total = await table.count_documents(query)
        rows = (
            await table.find(query)
            .sort([("createdTime", -1), ("id", 1)])
            .skip(start)
            .limit(size + 1)
            .to_list(length=size + 1)
        )
        more = len(rows) > size
        rows = rows[:size]
        ids = list(
            {
                i
                for row in rows
                for i in (
                    row.get("targetUid") or row.get("uid"),
                    row.get("operatorUid") or row.get("triggerId"),
                )
                if i
            }
        )
        profiles = {row["id"]: row async for row in users.find({"id": {"$in": ids}})}

        def summary(id):
            v = profiles.get(id)
            if not v:
                return None
            return {
                "uid": id,
                "nickname": v.get("nickname"),
                "icon": v.get("icon"),
                "level": get_level(v.get("reputation", 0) or 0),
                "reputation": v.get("reputation", 0),
                "role": v.get("role", 0),
            }

        items = []
        for row in rows:
            kind = row.get("noticeType", row.get("type", 0))
            items.append(
                {
                    # iOS reads the notice id from notificationId and sends it to
                    # notice/{id}/accept; role invites only have "id"
                    "notificationId": row.get("notificationId") or row.get("id"),
                    "noticeId": row.get("id"),
                    "ndcId": ndcId,
                    "type": kind,
                    "status": row.get("status", 0),
                    "title": row.get("title"),
                    "content": row.get("content"),
                    "createdTime": row.get("createdTime"),
                    "modifiedTime": row.get("modifiedTime", row.get("createdTime")),
                    "penaltyType": row.get("penaltyType", 0),
                    "penaltyValue": row.get("penaltyValue", 0),
                    "targetUser": summary(row.get("targetUid") or row.get("uid")),
                    "operator": summary(row.get("operatorUid") or row.get("triggerId")),
                    "extensions": row.get("extensions") or {},
                }
            )
        return Base.Answer(
            {
                "noticeList": items,
                "noticeCount": total,
                "communityMap": {},
                "paging": {
                    "nextPageToken": str2b85(str(start + size)) if more else None,
                    "prevPageToken": str2b85(str(max(0, start - size)))
                    if start
                    else None,
                },
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@notification_methods.post("/g/s/notification/checked")
@notification_methods.post("/x{ndcId}/s/notification/checked")
async def check_notifications(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    db = await Database().init()
    table = db.get(f"x{ndcId}", "Notifications")

    await table.update_many(
        {"uid": trigger_uid, "read": {"$ne": True}},
        {"$set": {"read": True}},
    )

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


@notification_methods.delete("/g/s/notification/{notificationId}")
@notification_methods.delete("/x{ndcId}/s/notification/{notificationId}")
async def delete_notification(request: Request, notificationId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    db = await Database().init()
    table = db.get(f"x{ndcId}", "Notifications")

    result = await table.delete_one({"id": notificationId, "uid": trigger_uid})
    db.close()

    if result.deleted_count == 0:
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    return Base.Answer(spent_time=timestamp() - t1)


@notification_methods.delete("/g/s/notification")
@notification_methods.delete("/x{ndcId}/s/notification")
async def clear_notifications(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    db = await Database().init()
    table = db.get(f"x{ndcId}", "Notifications")

    await table.delete_many({"uid": trigger_uid})
    db.close()

    return Base.Answer(spent_time=timestamp() - t1)
