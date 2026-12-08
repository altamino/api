from json import dumps
from time import time as timestamp
from uuid import UUID, uuid4, uuid5

from fastapi import APIRouter, Request

from helpers import discover_engine as engine
from helpers.acm_topics import CATEGORY_IDS
from helpers.community_discovery import (
    normalize_segment,
    request_content_segment,
    resolve_segment,
)
from helpers.community_discovery import (
    select as discover_communities,
)
from helpers.community_ranking import public_filter
from helpers.concurrency import gather_map
from helpers.config import Config
from helpers.database.mongo import Database
from helpers.decorators.validauth import validauth_required
from helpers.functions import calculate_page_tokens, parse_page_token
from helpers.routers.cachable import CachableRoute
from objects import Base, Communities, Errors

configurations = APIRouter()
configurations.route_class = CachableRoute


@configurations.post("/g/s/safe-browsing")
@configurations.post("/x{ndcId}/s/safe-browsing")
async def safe_browsing(request: Request, ndcId: int = 0):
    data = request.state.json_body
    url = data.get("url")
    if url is None:
        return Errors.InvalidRequest()

    return Base.Answer({})


@configurations.get("/g/s/community/configuration")
async def global_configs(request: Request):
    return Base.Answer(
        {
            "configuration": {
                "appearance": {},
                "page": {},
                "module": {
                    "post": {
                        "enabled": True,
                        "postType": {
                            "screeningRoom": {
                                "privilege": {"type": 5, "minLevel": 100},
                                "enabled": True,
                            },
                            "story": {"privilege": {"type": 1}, "enabled": True},
                            "liveMode": {
                                "privilege": {"type": 5, "minLevel": 100},
                                "enabled": True,
                            },
                            "publicChatRooms": {
                                "privilege": {"type": 5, "minLevel": 100},
                                "enabled": True,
                            },
                        },
                    },
                    "chat": {
                        "enabled": True,
                        "spamProtectionEnabled": True,
                        "avChat": {
                            "screeningRoomEnabled": True,
                            "audioEnabled": True,
                            "videoEnabled": False,
                            "audio2Enabled": True,
                        },
                        "publicChat": {
                            "privilege": {"type": 5, "minLevel": 100},
                            "enabled": True,
                        },
                    },
                },
                "general": {"videoUploadPolicy": 1},
            }
        }
    )


@configurations.get("/g/s/client-config/content-language-settings")
async def lang_configs(request: Request):
    uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        segment = await resolve_segment(db, uid, request=request)
        return Base.Answer({"contentLanguageSettings": {"language": segment}})
    finally:
        db.close()


@configurations.get("/g/s/eventlog/profile")
@validauth_required
async def eventlog_config(request: Request):
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    uid = request.state.session.get("uid", str(uuid4()))

    db = await Database().init()
    try:
        segment = await resolve_segment(db, uid, request=request)
    finally:
        db.close()
    return Base.Answer(
        {
            "globalStrategyInfo": '{"expIds": "landing_option_exp:EXP,community_members_common_channel:RESERVED,coupon_push:CONTROL,user_vector_community_similarity_channel:EXP,retention_sr_push:CONTROL,chat_members_common_channel:CONTROL,community_tab_exp:CONTROL"}',
            "uid": uid,
            "contentLanguage": segment,
            "signUpStrategy": 2,
            "landingOption": 4,
            "needsBirthDateUpdate": False,
            "interestPickerStyle": 2,
            "showStoreBadge": False,
            "auid": uid,
            "needTriggerInterestPicker": False,
            "participatedExperiments": {
                "retentionSrPush": 1,
                "couponPush": 2,
                "communityMembersCommonChannel": 3,
                "chatMembersCommonChannel": 1,
                "landingOptionExp": 2,
                "communityTabExp": 1,
                "userVectorCommunitySimilarityChannel": 2,
            },
        }
    )


@configurations.get("/g/s/community-collection/supported-languages")
async def supported_languages_config(request: Request):
    return Base.Answer({"supportedLanguages": Config.LANG_SEGMENTS})


# GET /g/s/membership: routers/amino_plus.py
async def membership_config(request: Request):
    return Base.Answer(
        {
            "accountMembershipEnabled": True,
            "hasAnyAppleSubscription": False,
            "hasAnyAndroidSubscription": False,
            "membership": None,
            "premiumFeatureEnabled": True,
        }
    )


@configurations.get("/g/s/client-config/appearance-settings")
async def appearance_configs(request: Request):
    return Base.Answer(
        {
            "appearanceSettings": {
                "backgroundMediaList": [
                    [
                        100,
                        "https://media.altamino.top/always-static/global-background.jpg",
                        None,
                    ]
                ],
                "primaryColor": "#000000",
            }
        }
    )


@configurations.get("/g/s/reminder/full-check")
@configurations.get("/x{ndcId}/s/reminder/full-check")
@validauth_required
async def full_reminder_configs(request: Request, ndcId: int = 0):
    return Base.Answer({"reminderFullCheckResult": {"hasReminder": False}})


@configurations.get("/g/s/auth/config-v2")
async def some_auth_config(request: Request):
    return Base.Answer(
        {"mobileSignUpProviderList": []}
    )  # [8] <- allow phone register & login


@configurations.post("/g/s/client-config")
async def client_configs(request: Request):
    # t1 = timestamp()
    # data = request.state.json_body

    return Base.Answer(
        {"clientConfig": {}},
        # spent_time=timestamp()-t1
    )


@configurations.get("/g/s/auid")
async def auid_check(deviceId: str, request: Request):
    uid = request.state.session.get("uid", str(uuid4()))

    return Base.Answer({"auid": uid})


"""
{
"createdTime": "2022-06-07T18:45:41Z",
"contentPoolId": "en",
"moduleType": "TrendingTopic",
"status": 0,
"style": "GridTopicCard",
"uid": "08c1cd67-b007-48b1-b5c4-bf4ace1f0db1",
"moduleName": "Trending Topics",
"contentVariety": 0,
"customizable": False,
"moduleId": "3c4ea74e-b500-4c72-821f-0677a5078bde",
"extensions": None,
"userRemovable": False,
"isVirtual": False,
"contentObjectType": 128,
"dataUrl": "/topic/0/feed/topic?moduleId=3c4ea74e-b500-4c72-821f-0677a5078bde",
"displayName": "Trending",
"topicLocked": False,
"visibility": 1,
},
"""


# TODO
@configurations.put("/g/s/home/discover/content-modules")
async def edit_discover_modules(request: Request):
    return Base.Answer()


PICKS_TITLES = {
    "en": "Team's Picks",
    "pt": "Escolhas da equipe",
    "es": "Selección del equipo",
    "ru": "Выбор команды",
    "ar": "اختيارات الفريق",
    "zh-Hans": "团队精选",
    "fr": "Sélections de l'équipe",
}


# The native Discover adapter identifies modules by moduleId, not by dataUrl.
# A stable per-segment ID forces it to replace stale adapters when languages change.
_DISCOVER_BASE_IDS = {
    "banner": "1c4ea74e-b500-4c72-821f-0677a5078bdc",
    "picks": "5c4ea74e-b500-4c72-821f-0677a5078be0",
    "recommended": "2c4ea74e-b500-4c72-821f-0677a5078bdd",
}
_DISCOVER_SCOPED_IDS = {
    kind: {
        str(uuid5(UUID(base), "discover:" + lang)): lang
        for lang in Config.LANG_SEGMENTS
    }
    for kind, base in _DISCOVER_BASE_IDS.items()
}


def discover_module_id(kind, segment):
    return str(uuid5(UUID(_DISCOVER_BASE_IDS[kind]), "discover:" + segment))


async def discover_feed_segment(db, uid, request, language, moduleId, kind):
    scoped = _DISCOVER_SCOPED_IDS[kind].get(moduleId)
    if scoped or moduleId == _DISCOVER_BASE_IDS[kind]:
        # NDCLANG is the user's current selection. A request from an old adapter
        # must never reintroduce its previous language into the current feed.
        header = request_content_segment(request)
        if header:
            return header
        if (
            scoped
            and not normalize_segment(language)
            and not any(
                normalize_segment(request.query_params.get(k))
                for k in (
                    "language",
                    "segment",
                    "contentPoolId",
                    "contentLanguage",
                    "lang",
                )
            )
        ):
            return scoped
    return await resolve_segment(db, uid, language, request)


@configurations.get("/g/s/home/discover/content-modules")
async def discover_modules(request: Request, language: str | None = None):
    db = await Database().init()
    try:
        segment = await resolve_segment(
            db, request.state.session.get("uid"), language, request
        )
    finally:
        db.close()
    payload = {
        "contentModuleList": [
            {
                "createdTime": "2022-06-07T18:45:41Z",
                "contentPoolId": segment,
                "moduleType": "CustomizedBannerAds",
                "status": 0,
                "style": "BannerSizeTop",
                "uid": "08c1cd67-b007-48b1-b5c4-bf4ace1f0db1",
                "moduleName": "Top Banner",
                "contentVariety": 0,
                "customizable": True,
                "ext": {"adUnitId": "703920"},
                "moduleId": discover_module_id("banner", segment),
                "extensions": None,
                "userRemovable": False,
                "isVirtual": False,
                "contentObjectType": 151,
                "dataUrl": f"/topic/0/feed/banner-ads?moduleId={discover_module_id('banner', segment)}",
                "displayName": "Banners",
                "topicLocked": False,
                "visibility": 1,
            },
            {
                "createdTime": "2022-06-07T18:45:41Z",
                "contentPoolId": segment,
                "moduleType": "RecommendedCommunities",
                "status": 0,
                "style": "GeneralCommunityCard",
                "uid": "08c1cd67-b007-48b1-b5c4-bf4ace1f0db1",
                "moduleName": PICKS_TITLES[segment],
                "contentVariety": 0,
                "customizable": False,
                "moduleId": discover_module_id("picks", segment),
                "extensions": None,
                "userRemovable": False,
                "isVirtual": False,
                "contentObjectType": 16,
                "dataUrl": f"/topic/0/feed/topic?moduleId={discover_module_id('picks', segment)}",
                "displayName": PICKS_TITLES[segment],
                "topicLocked": False,
                "visibility": 1,
            },
            {
                "createdTime": "2022-06-07T18:45:41Z",
                "contentPoolId": segment,
                "moduleType": "RecommendedCommunities",
                "status": 0,
                "style": "GeneralCommunityCard",
                "uid": "08c1cd67-b007-48b1-b5c4-bf4ace1f0db1",
                "moduleName": "Recommended Communities",
                "contentVariety": 0,
                "customizable": False,
                "moduleId": discover_module_id("recommended", segment),
                "extensions": None,
                "userRemovable": False,
                "isVirtual": False,
                "contentObjectType": 16,
                "dataUrl": f"/topic/0/feed/community?moduleId={discover_module_id('recommended', segment)}",
                "displayName": "Recommended Communities",
                "topicLocked": False,
                "visibility": 1,
            },
            {
                "createdTime": "2022-06-07T18:45:41Z",
                "contentPoolId": segment,
                "moduleType": "PopularStories",
                "status": 0,
                "style": "GeneralStoryCard",
                "uid": "08c1cd67-b007-48b1-b5c4-bf4ace1f0db1",
                "moduleName": "Popular Stories",
                "contentVariety": 0,
                "customizable": False,
                "moduleId": "4c4ea74e-b500-4c72-821f-0677a5078bdf",
                "extensions": None,
                "userRemovable": False,
                "isVirtual": False,
                "contentObjectType": 1,
                "contentObjectSubtype": 9,
                "dataUrl": "/topic/0/feed/story?moduleId=4c4ea74e-b500-4c72-821f-0677a5078bdf",
                "displayName": "Popular Stories",
                "topicLocked": False,
                "visibility": 1,
            },
        ],
        "showStoreBadge": False,
    }
    db = await Database().init()
    try:
        payload["contentModuleList"] = await engine.compose(
            db, segment, payload["contentModuleList"]
        )
        return Base.Answer(payload)
    finally:
        db.close()


@configurations.get("/g/s/topic/0/feed/community")
async def feed_community(
    request: Request,
    moduleId: str | None = None,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
    language: str | None = None,
    categoryId: int | None = None,
):
    if moduleId is None:
        return Errors.InvalidRequest()

    t1 = timestamp()
    size = size if 0 < size <= 100 else 25
    start = max(0, start)
    if pageToken:
        start = parse_page_token(pageToken, start)

    uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if categoryId is not None and categoryId not in CATEGORY_IDS:
            return Errors.InvalidRequest()
        custom_lang, spec = await engine.find_spec(db, request, uid, language, moduleId)
        if custom_lang is not None:
            if not spec or spec["mode"] not in engine.COMM_MODES:
                return Base.Answer(engine.empty())
            return Base.Answer(
                await engine.community_page(
                    db, uid, custom_lang, spec, start, size, pageToken, categoryId
                )
            )
        segment = await discover_feed_segment(
            db, uid, request, language, moduleId, "recommended"
        )
        result = await discover_communities(
            db,
            uid,
            mode="general",
            language=segment,
            start=start,
            size=size,
            pageToken=pageToken,
            exclude_joined=True,
            category_id=categoryId,
        )
        return Base.Answer(result, spent_time=timestamp() - t1)
    finally:
        db.close()


# temp
@configurations.get("/g/s/topic/0/feed/topic")
async def feed_topic(
    request: Request,
    moduleId: str | None = None,
    start: int = 0,
    size: int = 15,
    pageToken: str | None = None,
    language: str | None = None,
    categoryId: int | None = None,
):
    if moduleId is None:
        return Errors.InvalidRequest()

    t1 = timestamp()
    size = size if 0 < size <= 100 else 25
    start = max(0, start)
    if pageToken:
        start = parse_page_token(pageToken, start)

    uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        table = db.get(table="Communities")
        if categoryId is not None and categoryId not in CATEGORY_IDS:
            return Errors.InvalidRequest()
        segment = await discover_feed_segment(
            db, uid, request, language, moduleId, "picks"
        )
        query = public_filter(segment) | {"isSelected": True}
        if categoryId is not None:
            query["mainTopics"] = categoryId

        total_count = await table.count_documents(query)
        items = [
            item
            async for item in table.find(query)
            .sort([("pickOrder", 1), ("id", 1)])
            .skip(start)
            .limit(size)
        ]
        communityList = await gather_map(
            lambda item: Communities.Info(item, db, uid), items
        )

        return Base.Answer(
            {
                "communityList": communityList,
                "paging": calculate_page_tokens(start, size, communityList),
                "allItemCount": total_count,
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@configurations.get("/g/s/topic/0/feed/story")
async def feed_story(
    request: Request,
    moduleId: str | None = None,
    start: int = 0,
    size: int = 15,
):
    if moduleId is None:
        return Errors.InvalidRequest()

    t1 = timestamp()
    return Base.Answer(
        {
            "paging": {},
            "itemList": [],
            "allItemCount": 0,
        },
        spent_time=timestamp() - t1,
    )


_BANNER_MODULE_ID = "1c4ea74e-b500-4c72-821f-0677a5078bdc"
_DEFAULT_BANNERS = [
    (
        "https://media.altamino.top/always-static/welcome.jpg",
        "",
        "https://t.me/altamino",
    ),
    (
        "https://media.altamino.top/always-static/warning.jpg",
        "",
        "https://github.com/altamino",
    ),
]


def _banner_item(
    position: int, image_url: str, landing_url: str, deep_link: str = "ndc://e"
) -> dict:
    n = position + 1
    return {
        "objectId": str(n),
        "imageUrl": image_url,
        "adCampaignId": n,
        "deepLink": deep_link,
        "strategyInfo": dumps(
            {
                "scenarioType": "banner-703920",
                "objectId": "804584",
                "imageUrl": image_url,
                "landingUrl": landing_url,
                "reqId": str(uuid4()),
                "adUnitId": 703920,
                "uiPos": n,
                "objectType": "ad_campaign",
            }
        ),
        "objectType": 153,
    }


@configurations.get("/g/s/topic/0/feed/banner-ads")
async def banner(
    request: Request,
    moduleId: str | None = None,
    adUnitId: int = 703920,
    language: str | None = None,
):
    if moduleId is None:
        return Errors.InvalidRequest()
    if moduleId != _BANNER_MODULE_ID and moduleId not in _DISCOVER_SCOPED_IDS["banner"]:
        return Errors.DataNotExist()

    pairs = _DEFAULT_BANNERS
    db = await Database().init()
    try:
        segment = await discover_feed_segment(
            db, request.state.session.get("uid"), request, language, moduleId, "banner"
        )
        table = db.get(table="DiscoverBanners")
        if await table.count_documents({}, limit=1):
            rows = (
                await table.find(
                    {
                        "enabled": {"$ne": False},
                        "segment": {"$in": [segment, "all", None]},
                    }
                )
                .sort([("order", 1), ("id", 1)])
                .to_list(None)
            )
            # Local banners have their own order, followed by shared global banners.
            rows.sort(key=lambda b: 0 if b.get("segment") == segment else 1)
            pairs = [
                (
                    b.get("imageUrl", ""),
                    b.get("landingUrl", ""),
                    b.get("deepLink") or "ndc://e",
                )
                for b in rows
            ]
    finally:
        db.close()

    items = [
        _banner_item(i, img, link, deepLink)
        for i, (img, link, deepLink) in enumerate(pairs)
    ]
    return Base.Answer({"paging": {}, "itemList": items, "allItemCount": len(items)})


async def discover_chats(
    request: Request,
    moduleId: str = "",
    start: int = 0,
    size: int = 20,
    pageToken: str | None = None,
    language: str | None = None,
):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        lang, spec = await engine.find_spec(db, request, uid, language, moduleId)
        if not spec or spec["mode"] not in engine.CHAT_MODES:
            return Base.Answer(engine.empty(True))
        return Base.Answer(
            await engine.chat_page(db, uid, lang, spec, start, size, pageToken)
        )
    finally:
        db.close()


@configurations.get("/g/s/topic/0/feed/spotlight")
async def discover_spotlight_feed(
    request: Request,
    moduleId: str = "",
    start: int = 0,
    size: int = 15,
    pageToken: str | None = None,
    language: str | None = None,
):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        lang, spec = await engine.find_spec(db, request, uid, language, moduleId)
        if not spec or spec["mode"] not in engine.spotlight.MODES:
            return Base.Answer(engine.spotlight.empty())
        return Base.Answer(
            await engine.spotlight.page(db, uid, lang, spec, start, size, pageToken)
        )
    finally:
        db.close()


# ================================================================== community-scoped config wrappers, empty
# discovery catalogues and topic feeds (merged from gap_acm / gap_misc / gap_ios)

_EMPTY_ROUTES = (
    ("/g/s/persona/bookmarked-topics", "topicList", {}),
    ("/g/s/persona/interest-detail", "interestDetails", {}),
    ("/g/s/persona/onboarding-interests", "sections", {"pickedInterestList": []}),
    ("/g/s/persona/interest", "interestList", {}),
    ("/g/s/topic/featured-topics", "topicList", {"language": "en"}),
    ("/g/s/topic/suggest-topics", "topicList", {"language": "en"}),
    ("/g/s/topic/trending", "topicList", {"language": "en", "allItemCount": 0}),
    ("/x{ndcId}/s/topic/trending", "topicList", {"language": "en", "allItemCount": 0}),
    ("/g/s/rcmd/users", "rcmdUsersList", {}),
    (
        "/g/s/search/others",
        "sectionList",
        {"communityInfoMapping": {}, "userProfileMapping": {}},
    ),
    ("/g/s/asset/font", "assetList", {"total": 0}),
    ("/g/s/asset/text-animation", "assetList", {"total": 0}),
    ("/g/s/asset/sound/section", "sectionList", {}),
    ("/g/s/asset/sound/category2", "categoryList", {}),
    ("/g/s/asset/sound/search2", "assetList", {"total": 0}),
)


def _empty(key, **extra):
    async def handler(request: Request, ndcId: int = 0):
        t1 = timestamp()
        return Base.Answer(
            dict({key: [], "paging": {}}, **extra), spent_time=timestamp() - t1
        )

    return handler


for _path, _key, _extra in _EMPTY_ROUTES:
    configurations.add_api_route(_path, _empty(_key, **_extra), methods=["GET"])


@configurations.get("/g/s/asset/sound/count")
async def sound_count(request: Request):
    t1 = timestamp()
    return Base.Answer(
        {"count": 0, "total": 0, "countMapping": {}}, spent_time=timestamp() - t1
    )


@configurations.get("/g/s/asset/sound/category2/children")
async def sound_children(request: Request):
    t1 = timestamp()
    return Base.Answer({"categoryList": [], "paging": {}}, spent_time=timestamp() - t1)


@configurations.get("/x{ndcId}/s/eventlog/profile")
async def community_eventlog(request: Request, ndcId: int):
    """Community-scoped variant of /g/s/eventlog/profile."""
    return await eventlog_config(request=request)


@configurations.get("/x{ndcId}/s/auid")
async def community_auid(request: Request, ndcId: int, deviceId: str = ""):
    """Community-scoped variant of /g/s/auid."""
    return await auid_check(deviceId=deviceId, request=request)


@configurations.post("/g/s/attribution/user")
@configurations.post("/x{ndcId}/s/attribution/user")
@configurations.post("/g/s/headline/channel")
@configurations.post("/x{ndcId}/s/headline/channel")
@configurations.post("/g/s/feed/vote")
@configurations.post("/x{ndcId}/s/feed/vote")
async def acknowledged(request: Request, ndcId: int = 0):
    """Analytics/onboarding signals the app fires and forgets."""
    t1 = timestamp()
    await request.body()
    return Base.Answer(spent_time=timestamp() - t1)


@configurations.get("/g/s/push/check")
async def push_check(request: Request):
    t1 = timestamp()
    return Base.Answer(spent_time=timestamp() - t1)


@configurations.post("/g/s/persona/bookmarked-topics/reorder")
@configurations.post("/g/s/topic/{topicId}/unbookmark")
async def topic_no_op(request: Request, topicId: int | None = None):
    t1 = timestamp()
    await request.body()
    return Base.Answer(spent_time=timestamp() - t1)


@configurations.get("/g/s/interest/{interestId}/topics")
@configurations.get("/g/s/topic/{topicId}/feed/story/explore")
@configurations.get("/g/s/topic/{topicId}/feed/story/recommendation")
async def topic_feeds(
    request: Request, interestId: str | None = None, topicId: int | None = None
):
    t1 = timestamp()
    return Base.Answer(
        {
            "topicList": [],
            "threadList": [],
            "storyList": [],
            "blogList": [],
            "sectionList": [],
            "communityInfoMapping": {},
            "userProfileMapping": {},
            "paging": {},
        },
        spent_time=timestamp() - t1,
    )


@configurations.get("/g/s/topic/{topicId}/feed/chat")
async def topic_chat_feed(
    request: Request,
    topicId: int,
    moduleId: str = "",
    start: int = 0,
    size: int = 20,
    pageToken: str | None = None,
    language: str | None = None,
):
    if topicId == 0 and moduleId:
        return await discover_chats(
            request=request,
            moduleId=moduleId,
            start=start,
            size=size,
            pageToken=pageToken,
            language=language,
        )
    return await topic_feeds(request=request, topicId=topicId)


@configurations.get("/g/s/community-collection/{collectionId}/communities")
async def collection_communities(
    request: Request, collectionId: str, start: int = 0, size: int = 25
):
    t1 = timestamp()
    return Base.Answer({"communityList": [], "paging": {}}, spent_time=timestamp() - t1)


@configurations.get("/g/s/community-collection/{collectionId}/sections")
async def collection_sections(request: Request, collectionId: str):
    t1 = timestamp()
    return Base.Answer({"sectionList": [], "paging": {}}, spent_time=timestamp() - t1)


@configurations.get("/g/s/topic/search")
@configurations.get("/x{ndcId}/s/topic/search")
async def topic_search(request: Request, ndcId: int = 0, q: str = ""):
    t1 = timestamp()
    return Base.Answer({"topicList": [], "paging": {}}, spent_time=timestamp() - t1)
