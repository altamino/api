"""Explicit bulk check-in, using exactly the existing single-community rewards."""

import json
import logging
from time import monotonic

from fastapi import APIRouter, Request

from helpers.checkins import build_checkin_history_obj
from helpers.community_access import is_member
from helpers.database.mongo import Database
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors
from routers.profile import _claim_daily_reward

bulk_checkin = APIRouter(route_class=CachableRoute)
log = logging.getLogger(__name__)


@bulk_checkin.post("/g/s/check-in/all")
@turtlelimiter(limit=3, period=TurtleTime.minute, tag="bulk-checkin")
async def check_in_all(request: Request):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(lang=request.state.lang)
    uid = request.state.session.get("uid")
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    try:
        body = request.state.json_body
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return Errors.CantProcessData(lang=request.state.lang)
    start = request.query_params.get("start", body.get("start", 0))
    try:
        if isinstance(start, bool) or not isinstance(start, (str, int)):
            raise ValueError
        start = int(start)
        if start < 0:
            raise ValueError
    except (ValueError, TypeError):
        return Errors.CantProcessData(lang=request.state.lang)
    db = await Database().init()
    try:
        user = await db.get(table="Users").find_one(
            {"id": uid}, {"communityList": 1, "status": 1}
        )
        if not user:
            return Errors.AccountNotExist(lang=request.state.lang)
        if user.get("status", 0) in (5, 9, 10, 11):
            return Errors.Forbidden(lang=request.state.lang)
        # never trust caller ids; only this account's active memberships
        ids = list(
            dict.fromkeys(
                n
                for n in user.get("communityList", [])
                if isinstance(n, int) and not isinstance(n, bool) and n > 0
            )
        )
        if start > len(ids):
            return Errors.CantProcessData(lang=request.state.lang)
        results = []
        coins, reputation, claimed, already, failed, skipped = 0.0, 0, 0, 0, 0, 0
        coin_attempted = False
        started = monotonic()
        for ndc_id in ids[start:]:
            # bound work; retaps continue without double-paying (atomic date marker)
            if len(results) >= 500 or monotonic() - started > 22:
                break
            try:
                if not await is_member(db, ndc_id, uid):
                    results.append({"ndcId": ndc_id, "status": "skipped"})
                    skipped += 1
                    continue
                response = await _claim_daily_reward(
                    request=request,
                    ndcId=ndc_id,
                    skip_member_check=True,
                    claim_coins=not coin_attempted,
                    include_wallet=False,
                )
                data = json.loads(response.body)
                code = data.get("api:statuscode")
                if code == 0:
                    coin_attempted = True
                    reward = float(data.get("claimedCoins", 0))
                    rep = int(data.get("earnedReputationPoint", 0))
                    coins += reward
                    reputation += rep
                    claimed += 1
                    results.append(
                        {
                            "ndcId": ndc_id,
                            "status": "claimed",
                            "earnedCoins": reward,
                            "earnedReputationPoint": rep,
                            "consecutiveCheckInDays": data["consecutiveCheckInDays"],
                            "checkInHistory": data["checkInHistory"],
                            "userProfile": data["userProfile"],
                        }
                    )
                elif code == 2601:
                    row = await db.get(f"x{ndc_id}", table="Users").find_one(
                        {"id": uid}
                    )
                    history = build_checkin_history_obj(row or {})
                    already += 1
                    results.append(
                        {
                            "ndcId": ndc_id,
                            "status": "already",
                            "consecutiveCheckInDays": history["consecutiveCheckInDays"],
                            "checkInHistory": history,
                        }
                    )
                else:
                    failed += 1
                    results.append({"ndcId": ndc_id, "status": "failed", "code": code})
            except Exception as e:
                # log id/exception type only; no body, credentials, or account details
                log.warning(
                    "Bulk check-in failed in community %s: %s",
                    ndc_id,
                    type(e).__name__,
                )
                failed += 1
                results.append({"ndcId": ndc_id, "status": "failed"})
        wallet = await db.get(table="Users").find_one({"id": uid}, {"coins": 1})
        balance = round(float((wallet or {}).get("coins", 0)), 2)
        return Base.Answer(
            {
                "checkInCount": claimed,
                "alreadyCheckedInCount": already,
                "failedCount": failed,
                "skippedCount": skipped,
                "remainingCount": max(0, len(ids) - start - len(results)),
                "nextStart": start + len(results),
                "totalCommunities": len(ids),
                "earnedCoins": round(coins, 2),
                "earnedReputationPoint": reputation,
                "totalCoins": int(balance),
                "totalCoinsFloat": balance,
                "checkInResultList": results,
            }
        )
    finally:
        db.close()
