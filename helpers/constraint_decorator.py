from functools import wraps
from time import time as timestamp

from fastapi import Request

from helpers.database.mongo import Database
from objects import Errors
from objects.types import UserRole


def not_banned(check_global: bool = True):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            t1 = timestamp()
            request: Request = kwargs["request"]
            session = request.state.session

            if not session["validsession"]:
                return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

            uid = session["uid"]
            ndcId = kwargs.get("ndcId", 0)

            db = await Database().init()
            try:
                if check_global or ndcId == 0:
                    row = await db.get(table="Users").find_one(
                        {"id": uid}, {"status": 1}
                    )
                    if row and row.get("status", 0) == 9:
                        return Errors.UserBanned(
                            timestamp() - t1, lang=request.state.lang
                        )

                if ndcId != 0:
                    row = await db.get(f"x{ndcId}", "Users").find_one(
                        {"id": uid}, {"status": 1}
                    )
                    if row and row.get("status", 0) == 9:
                        return Errors.UserBanned(
                            timestamp() - t1, lang=request.state.lang
                        )
            finally:
                db.close()

            return await func(*args, **kwargs)

        return wrapper

    return decorator


async def blocked_between(db, a: str | None, b: str | None) -> bool:
    """True if either account has blocked the other (global block list)."""
    if not a or not b or a == b:
        return False
    rows = (
        await db.get(table="Users")
        .find({"id": {"$in": [a, b]}}, {"id": 1, "blockedUidList": 1})
        .to_list(length=2)
    )
    by_id = {row["id"]: row for row in rows}
    return b in (by_id.get(a, {}).get("blockedUidList") or []) or a in (
        by_id.get(b, {}).get("blockedUidList") or []
    )


def not_blocked(param: str = "userId"):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            t1 = timestamp()
            request: Request = kwargs["request"]
            session = request.state.session

            if not session["validsession"]:
                return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

            target_uid = kwargs.get(param)
            uid = session["uid"]

            if target_uid and target_uid != uid:
                db = await Database().init()
                try:
                    row = await db.get(table="Users").find_one(
                        {"id": target_uid}, {"blockedUidList": 1}
                    )
                    trigger_row = await db.get(table="Users").find_one(
                        {"id": uid}, {"role": 1}
                    )
                    if (
                        row
                        and uid in row.get("blockedUidList", [])
                        and not UserRole.is_global_staff(trigger_row.get("role", 0))
                    ):
                        return Errors.NotEnoughRights(
                            timestamp() - t1, lang=request.state.lang
                        )
                finally:
                    db.close()

            return await func(*args, **kwargs)

        return wrapper

    return decorator
