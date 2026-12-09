import re

from objects.types import OnlineStatus

from .medialist import MediaList

LEVEL_REPUTATION = {
    1: 0,
    2: 5,
    3: 10,
    4: 25,
    5: 50,
    6: 100,
    7: 200,
    8: 500,
    9: 1000,
    10: 2000,
    11: 3000,
    12: 5000,
    13: 7000,
    14: 10000,
    15: 20000,
    16: 40000,
    17: 60000,
    18: 100000,
    19: 250000,
    20: 500000,
}


MOOD_STICKER = re.compile(
    r"e/(?:[0-9a-fA-F]{2}){1,32}"
)  # system emoji encoded by the app as hex UTF-8


def mood_sticker(row, ndcId: int):
    """Community mood: a system emoji or saved store/custom sticker copy."""
    value = row.get("moodStickerId") if ndcId else None
    if not isinstance(value, str):
        return None
    if MOOD_STICKER.fullmatch(value):
        return {"stickerId": value, "status": 0}
    copy = row.get("moodSticker")
    return (
        dict(copy)
        if isinstance(copy, dict) and copy.get("stickerId") == value
        else None
    )


def get_level(reputation: int) -> int:
    level = 0
    for lvl, req in LEVEL_REPUTATION.items():
        if reputation >= req:
            level = lvl
        else:
            break
    return level


class User:
    @staticmethod
    def OwnSensetiveProfile(row):
        iconFrame = row.get("iconFrame")
        if iconFrame is None:
            iconFrame = {}

        return {
            "iconFrameId": iconFrame.get("frameId"),
            "avatarFrame": iconFrame or None,
            "username": None,
            "status": row.get("status", 0),
            "uid": row["id"],
            "modifiedTime": row.get("modifiedTime"),
            "createdTime": row["createdTime"],
            "accountMembershipStatus": int(row.get("isPaidSubscriber", 0)),
            "twitterID": None,
            "googleID": row.get("googleId"),
            "appleID": None,
            "facebookID": None,
            "role": row.get("role", 0),
            "aminoIdEditable": True,
            "aminoId": row["aminoId"],
            "activation": 1,
            "phoneNumberActivation": 0,
            "emailActivation": 1,
            "nickname": row.get("nickname"),
            "mediaList": MediaList.List(row.get("mediaList")),
            "icon": row.get("icon"),
            "securityLevel": 3,  # unknown
            "phoneNumber": None,
            "membership": None,
            "advancedSettings": {"analyticsEnabled": 0},
            "email": row["email"],
            "extensions": {
                "isMemberOfTeamAmino": row.get("isTeamMember", False),
                "contentLanguage": row.get("lang", "en"),
                "adsFlags": 2147483647,  # change to hide ads
                "adsLevel": 2,  # change to hide ads
                "deviceInfo": {
                    "lastClientType": 100  # not stored in memory; unused
                },
                "popupConfig": {
                    "ads": {"status": 0, "lastPopupTime": "1970-01-01T00:00:00Z"}
                },
                "mediaLabAdsMigrationAugust2020": True,
                "adsEnabled": False,
            },
        }

    @staticmethod
    def OwnNonSensetiveProfile(
        row, ndcId: int = 0, extensions: dict = {}, membershipStatus: int = 0
    ):
        """Profile for another community; triggerUserId is the viewer."""
        ndcId = int(ndcId)
        iconFrame = row.get("iconFrame")
        if iconFrame is None:
            iconFrame = {}

        return {
            "iconFrameId": iconFrame.get("frameId"),
            "avatarFrame": iconFrame or None,
            "status": row["status"],
            "uid": row["id"],
            "modifiedTime": row["modifiedTime"],
            "createdTime": row["createdTime"],
            "role": row.get("role", 0),
            "aminoId": row.get("aminoId"),
            "nickname": row["nickname"],
            "tagList": row.get("tagList", []),
            "mediaList": MediaList.List(row.get("mediaList")),
            "icon": row.get("icon"),
            "accountMembershipStatus": int(row.get("isPaidSubscriber", 0)),
            "ndcId": ndcId,  # 0 is global
            "isGlobal": ndcId == 0,
            "isBot": row.get("isBot", False),
            "reputation": 0 if ndcId == 0 else row.get("reputation", 0),
            "level": 0 if ndcId == 0 else get_level(row.get("reputation", 0)),
            "mood": None,
            "content": ((row.get("description") or "").strip()),
            "joinedCount": len(row["following"]),
            "followingStatus": 0,
            "membersCount": len(row["whoFollows"]),
            "storiesCount": 0,
            "blogsCount": (0 if ndcId else 0),  # TODO: fill when communities exist
            "postsCount": (0 if ndcId else 0),  # TODO: fill when communities exist
            "backgroundColor": row.get("backgroundColor"),
            "extensions": {
                "featuredType": row.get("featuredType", 0),
                "tagList": row.get("tagList", []),
                "customTitles": row.get("titles", []),
                "backgroundColor": row.get("backgroundColor"),
                "style": {
                    "backgroundColor": row.get("backgroundColor"),
                    "backgroundMediaList": MediaList.List(
                        row.get("backgroundMediaList")
                    ),
                },
                "isMemberOfTeamAmino": row.get("isTeamMember", False),
            }
            | extensions,
            "moodSticker": mood_sticker(row, ndcId),
            "consecutiveCheckInDays": (None),  # TODO: fill when communities exist
            "onlineStatus": row.get("onlineStatus", OnlineStatus.OFFLINE),
            "isNicknameVerified": bool(row.get("isVerified", False)),
            "verified": bool(len(row.get("tagList", []))),  # keeps tagList working
            "notificationSubscriptionStatus": 0,
            "pushEnabled": True,
            "membershipStatus": membershipStatus,
            "commentsCount": row.get("commentsCount", 0),
        }

    @staticmethod
    def OtherProfile(
        row,
        triggerUserId: str | None = None,
        ndcId: int = 0,
        extensions: dict = {},
        membershipStatus: int | None = None,
    ):
        ndcId = int(ndcId)
        followingStatus = 0
        if triggerUserId is None:
            followingStatus = 0
        elif triggerUserId in row["whoFollows"] and triggerUserId in row["following"]:
            followingStatus = 3
        elif triggerUserId in row["following"]:
            followingStatus = 2
        elif triggerUserId in row["whoFollows"]:
            followingStatus = 1
        else:
            followingStatus = 0

        if row["id"] == triggerUserId:
            followingStatus = 0

        if membershipStatus is not None:
            followingStatus = membershipStatus

        iconFrame = row.get("iconFrame")
        if iconFrame is None:
            iconFrame = {}

        icon = (
            None
            if extensions.get("hideUserProfile", False) or row.get("icon") == ""
            else row.get("icon")
        )

        return {
            "iconFrameId": iconFrame.get("frameId"),
            "avatarFrame": iconFrame or None,
            "status": row["status"],
            "uid": row["id"],
            "modifiedTime": row["modifiedTime"],
            "createdTime": row["createdTime"],
            "role": row.get("role", 0),
            "aminoId": row.get("aminoId"),
            "nickname": row["nickname"],
            "tagList": row.get("tagList", []),
            "mediaList": MediaList.List(row.get("mediaList", [])),
            "icon": icon,
            "accountMembershipStatus": int(row.get("isPaidSubscriber", 0)),
            "ndcId": ndcId,  # 0 is global
            "isGlobal": ndcId == 0,
            "isBot": row.get("isBot", False),
            "reputation": 0 if ndcId == 0 else row["reputation"],
            "level": 0 if ndcId == 0 else get_level(row.get("reputation", 0)),
            "mood": None if ndcId == 0 else row["mood"],
            "content": ((row.get("description") or "").strip()),
            "joinedCount": len(row["whoFollows"]),
            "followingStatus": followingStatus,
            "membersCount": len(row["followers"]),
            "storiesCount": 0,  # stories are not implemented
            "blogsCount": (0 if ndcId else 0),  # TODO: fill when communities exist
            "postsCount": (0 if ndcId else 0),  # TODO: fill when communities exist
            "extensions": {
                "featuredType": row.get("featuredType", 0),
                "tagList": row.get("tagList", []),
                "isMemberOfTeamAmino": row.get("isTeamMember", False),
                "customTitles": row.get("titles", []),
                "style": {
                    "backgroundColor": row.get("backgroundColor"),
                    "backgroundMediaList": MediaList.List(
                        row.get("backgroundMediaList")
                    ),
                },
            }
            | extensions,
            "moodSticker": mood_sticker(row, ndcId),
            "consecutiveCheckInDays": (None),  # TODO: fill when communities exist
            "onlineStatus": row.get("onlineStatus", OnlineStatus.OFFLINE),
            "isNicknameVerified": bool(row.get("isVerified", False)),
            "verified": bool(len(row.get("tagList", []))),  # keeps tagList working
            "notificationSubscriptionStatus": 0,
            "pushEnabled": True,
            "membershipStatus": membershipStatus,
            "commentsCount": row.get("commentsCount", 0),
        }

    # onlineStatus 1=online 2=offline; allowance 1=all 2=followers 3=none
    @staticmethod
    def GetUserInfo(
        row,
        ndcId: int = 0,
        triggerUserId: str | None = None,
        extensions: dict = {},
        membershipStatus: int | None = None,
    ):
        ndcId = int(ndcId)
        who_follows = row.get("whoFollows") or []
        following = row.get("following") or []
        followingStatus = 0
        if triggerUserId is None:
            followingStatus = 0
        elif triggerUserId in who_follows and triggerUserId in following:
            followingStatus = 3
        elif triggerUserId in following:
            followingStatus = 2
        elif triggerUserId in who_follows:
            followingStatus = 1
        else:
            followingStatus = 0

        if row.get("id") == triggerUserId:
            followingStatus = 0

        if membershipStatus is not None:
            followingStatus = membershipStatus

        iconFrame = row.get("iconFrame")
        if iconFrame is None:
            iconFrame = {}
        icon = (
            None
            if (extensions or {}).get("hideUserProfile", False) or row.get("icon") == ""
            else row.get("icon")
        )
        return {
            "iconFrameId": iconFrame.get("frameId"),
            "avatarFrame": iconFrame or None,
            "status": row.get("status"),
            "uid": row.get("id"),
            "modifiedTime": row.get("modifiedTime"),
            "createdTime": row.get("createdTime"),
            "role": row.get("role", 0),
            "aminoId": row.get("aminoId"),
            "nickname": row.get("nickname"),
            "tagList": row.get("tagList", []),
            "fanClubList": [],
            "influencerInfo": row.get("influencerInfo"),
            "mediaList": MediaList.List(row.get("mediaList", [])),
            "icon": icon,
            "accountMembershipStatus": int(row.get("isPaidSubscriber", 0)),
            "ndcId": ndcId,  # 0 is global
            "isGlobal": ndcId == 0,
            "isBot": row.get("isBot", False),
            "reputation": 0 if ndcId == 0 else row.get("reputation", 0),
            "level": 0 if ndcId == 0 else get_level(row.get("reputation", 0)),
            "mood": None if ndcId == 0 else row.get("mood"),
            "moodSticker": mood_sticker(row, ndcId),
            "content": ((row.get("description") or "").strip()),
            "joinedCount": len(following),
            "followingStatus": followingStatus,
            "membersCount": len(who_follows),
            "storiesCount": 0,  # stories are not implemented
            "blogsCount": (0 if ndcId else 0),  # TODO: fill when communities exist
            "postsCount": (0 if ndcId else 0),  # TODO: fill when communities exist
            "extensions": {
                "featuredType": row.get("featuredType", 0),
                "tagList": row.get("tagList", []),
                "isMemberOfTeamAmino": row.get("isTeamMember", False),
                "customTitles": row.get("titles", []),
                "privilegeOfCommentOnUserProfile": row.get("allowanceWriteToWall"),
                "privilegeOfChatInviteRequest": row.get("allowanceWriteToPM"),
                "coverAnimation": "none",
                "deviceInfo": {
                    "lastClientType": 100  # TODO: lastClientType is sent to random users
                },
                "contentLanguage": row.get("lang", "en"),
                "style": {
                    "backgroundColor": row.get("backgroundColor"),
                    "backgroundMediaList": MediaList.List(
                        row.get("backgroundMediaList")
                    ),
                },
                "defaultBubbleId": "85045ed8-b05b-40de-907e-ec886889d086",
                "iconFrameId": "f3f280c5-a41a-4aa8-933a-4d740d67804e",
            }
            | extensions,
            "consecutiveCheckInDays": (
                None if ndcId == 0 else row.get("consecutiveCheckInDays", 0)
            ),  # TODO: fill when communities exist
            "onlineStatus": row.get("onlineStatus", OnlineStatus.OFFLINE),
            "isNicknameVerified": bool(row.get("isVerified", False)),
            "verified": bool(len(row.get("tagList", []))),  # keeps tagList working
            "notificationSubscriptionStatus": 0,
            "pushEnabled": True,
            "membershipStatus": followingStatus,
            "commentsCount": row.get("commentsCount", 0),
            "itemsCount": len(row.get("purchasedItems", {}).get("frames", []))
            + len(row.get("purchasedItems", {}).get("bubbles", [])),
            "visitPrivacy": 1,
            "visitorsCount": 0,  # TODO: store a real visitors count
        }
