from re import search
from time import time as timestamp

from fastapi import APIRouter, Request

from helpers.database.models import Global, ModelFabric
from helpers.database.mongo import Database
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.generator import Generator
from helpers.routers.cachable import CachableRoute
from objects import Base, Communities, Errors, Links

links = APIRouter()
links.route_class = CachableRoute


@links.post("/g/s/link-resolution")
@links.post("/g/s-x{ndcId}/link-resolution")
@links.post("/x{ndcId}/s/link-resolution")
@links.post("/g/s/link-translation")
@links.post("/g/s-x{ndcId}/link-translation")
@links.post("/x{ndcId}/s/link-translation")
@turtlelimiter(limit=5, period=TurtleTime.minute, tag="link-gen")
async def make_link(request: Request, ndcId: int = 0):
    t1 = timestamp()
    data = request.state.json_body

    # A JSON object or bool in either field would be read by MongoDB as a
    # filter operator or a numeric match, so both must be the plain types.
    if (
        not isinstance(data, dict)
        or type(data.get("objectType")) is not int
        or not isinstance(data.get("objectId"), str)
        or not data.get("objectId")
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    links_table = db.get(table="Links")

    if data["objectType"] == 0:
        if str(ndcId) in request.url.path:
            check_table = db.get(f"x{ndcId}", "Users")
        else:
            check_table = db.get(table="Users")
    elif data["objectType"] in [1, 2] or (data["objectType"] == 131 and ndcId == 0):
        check_table = db.get(f"x{ndcId}", "Blogs")
    elif data["objectType"] == 12:
        check_table = db.get(f"x{ndcId}", "Chats")
    elif data["objectType"] == 15:
        check_table = db.get(f"x{ndcId}", "Communities")
    else:
        db.close()
        print(data)
        return Errors.UnimplementedPath(timestamp() - t1, lang=request.state.lang)

    check = await check_table.find_one({"id": data["objectId"]})
    if check is None or (
        data["objectType"] == 131
        and (
            check.get("blogType") != 0
            or check.get("status") not in (0, None)
            or check.get("hidden")
            or check.get("isHidden")
            or (check.get("extensions") or {}).get("fansOnly")
        )
    ):
        db.close()
        return Errors.MythicData(timestamp() - t1, lang=request.state.lang)

    link = await links_table.find_one(
        {"objectId": data["objectId"], "objectType": data["objectType"], "ndcId": ndcId}
    )

    if link is None:
        if data["objectType"] == 0 and ndcId == 0:
            code = check["aminoId"]
        else:
            # A short code is the only handle for this object; retry on the
            # (unlikely) collision so two objects never share a code.
            code = Generator.RealString(8)
            for _ in range(10):
                if not await links_table.find_one({"code": code}, {"_id": 1}):
                    break
                code = Generator.RealString(8)
        link = ModelFabric.Construct(
            Global.Links,
            code=code,
            targetCode=data.get("targetCode", 1),
            objectId=data["objectId"],
            objectType=data["objectType"],
            ndcId=ndcId,
        )
        await links_table.insert_one(link)
    db.close()

    if data["objectType"] == 0:
        return Base.Answer(Links.User(link), spent_time=timestamp() - t1)
    elif data["objectType"] in [1, 2, 131]:
        return Base.Answer(
            _announcement_link(link)
            if ndcId == 0 and check.get("blogType") == 0
            else Links.Blog(link),
            spent_time=timestamp() - t1,
        )
    elif data["objectType"] == 12:
        return Base.Answer(Links.Chat(link), spent_time=timestamp() - t1)
    elif link["objectType"] == 15:
        return Base.Answer(Links.Community(link), spent_time=timestamp() - t1)


def _announcement_link(link):
    result = Links.Blog(dict(link, objectType=131))
    info = result["linkInfoV2"]
    info["path"] = f"g/announcement/{link['objectId']}"
    info["extensions"]["linkInfo"]["fullPath"] = (
        f"ndc://g/announcement/{link['objectId']}"
    )
    return result


@links.get("/g/s/link-resolution")
@links.get("/g/s/link-resolution")
@links.get("/x{ndcId}/s/link-resolution")
@links.get("/g/s/link-translation")
@links.get("/x{ndcId}/s/link-translation")
@links.get("/g/s/link-identify")
@links.get("/x{ndcId}/s/link-identify")
@turtlelimiter(limit=10, period=TurtleTime.minute, tag="link-res")
async def resolute_link(request: Request, q: str, ndcId: int = 0):
    t1 = timestamp()
    db = await Database().init()
    links_table = db.get(table="Links")

    match = search(r"(http|https):\/\/altamino.top\/(?P<type>.*)\/(?P<code>.*)", q)
    if match is None:
        code_type = None
        query = q
    else:
        code_type, query = match.group("type"), match.group("code")

    if query.startswith(
        "acm-"
    ):  # ACM login approved by the logged-in AltAmino (routers/acm_link_login.py)
        db.close()
        from routers.acm_link_login import approve

        return await approve(request, query, t1)

    if code_type == "c":
        cum_table = db.get(table="Communities")
        cum_data = await cum_table.find_one({"aminoId": query})
        db.close()
        if cum_data is None:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            Links.Community(
                {
                    "objectType": 16,
                    "ndcId": cum_data.get("id"),
                    "code": query,
                    "objectId": str(cum_data.get("id")),
                }
            ),
            spent_time=timestamp() - t1,
        )

    link = await links_table.find_one({"code": query})

    if code_type == "u" and link is None:
        gl_users_table = db.get(table="Users")
        link = await gl_users_table.find_one({"aminoId": query})
        db.close()
        if link is None:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            Links.User(
                {
                    "objectType": 0,
                    "ndcId": 0,
                    "code": query,
                    "objectId": str(link.get("id")),
                }
            ),
            spent_time=timestamp() - t1,
        )

    # Native ForwardActivity strips /p/ before asking the resolver.
    from uuid import UUID

    try:
        bare_blog_uuid = code_type is None and str(UUID(query)) == query.lower()
    except (ValueError, AttributeError, TypeError):
        bare_blog_uuid = False
    if (code_type == "p" or bare_blog_uuid) and link is None:
        blogs_table = db.get("x0", "Blogs")
        link = await blogs_table.find_one(
            {
                "id": query,
                "blogType": 0,
                "status": {"$in": [0, None]},
                "hidden": {"$ne": True},
                "isHidden": {"$ne": True},
                "extensions.fansOnly": {"$ne": True},
            }
        )
        db.close()
        if link is None:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            _announcement_link(
                {
                    "objectType": 131,
                    "ndcId": 0,
                    "code": query,
                    "objectId": str(link.get("id")),
                }
            ),
            spent_time=timestamp() - t1,
        )

    if link and link.get("ndcId") == 0 and link.get("objectType") in (1, 2, 131):
        post = await db.get("x0", "Blogs").find_one(
            {
                "id": link.get("objectId"),
                "blogType": 0,
                "status": {"$in": [0, None]},
                "hidden": {"$ne": True},
                "isHidden": {"$ne": True},
                "extensions.fansOnly": {"$ne": True},
            },
            {"id": 1},
        )
        db.close()
        if not post:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(_announcement_link(link), spent_time=timestamp() - t1)
    db.close()
    if link is None:
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    if link["objectType"] == 0:
        return Base.Answer(Links.User(link), spent_time=timestamp() - t1)
    elif link["objectType"] in [1, 2]:
        return Base.Answer(Links.Blog(link), spent_time=timestamp() - t1)
    elif link["objectType"] == 12:
        return Base.Answer(Links.Chat(link), spent_time=timestamp() - t1)


@links.get("/g/s/community/link-identify")
async def community_link_identify(request: Request, q: str = ""):
    from urllib.parse import urlsplit

    from helpers.community_access import is_member
    from helpers.community_ranking import public_filter
    from routers.acm_invitations import dto, valid_invitation

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = request.state.session["uid"]
    db = await Database().init()
    try:
        q = q.strip()[:512]
        invitation = await valid_invitation(db, q)
        table = db.get(table="Communities")
        if invitation:
            community = await table.find_one({"id": invitation["ndcId"], "status": 0})
        else:
            if "/invite/" in q:
                return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
            if "://" in q:
                try:
                    u = urlsplit(q)
                except ValueError:
                    return Errors.InvalidRequest(
                        timestamp() - t1, lang=request.state.lang
                    )
                if u.netloc not in (
                    "altamino.top",
                    "service.altamino.top",
                    "www.altamino.top",
                ) or not u.path.startswith("/c/"):
                    return Errors.InvalidRequest(
                        timestamp() - t1, lang=request.state.lang
                    )
                q = u.path[3:].strip("/")
            community = await table.find_one({"aminoId": q, "status": 0})
        if not community:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        ndc = community["id"]
        member = await is_member(db, ndc, uid)
        if (
            not invitation
            and not member
            and not await table.find_one(public_filter() | {"id": ndc}, {"id": 1})
        ):
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        pending = await db.get(f"x{ndc}", "MembershipRequests").find_one(
            {"uid": uid, "status": 1}, {"_id": 1}
        )
        response = {
            "community": await Communities.Info(community, db, uid),
            "path": f"x{ndc}/community/{ndc}",
            "isCurrentUserJoined": member,
            "isMembershipRequestedByCurrentUser": bool(pending),
        }
        if invitation:
            response.update(
                invitationId=invitation["invitationId"],
                invitation=await dto(db, invitation, uid),
            )
        return Base.Answer(response, spent_time=timestamp() - t1)
    finally:
        db.close()
