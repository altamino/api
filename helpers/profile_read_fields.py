# Fields consumed by User.GetUserInfo, OwnNonSensetiveProfile and mood_sticker.
# These are page DTO reads, not authorization or mutation projections.
OWN_FIELDS = {
    k: 1
    for k in (
        "aminoId",
        "backgroundColor",
        "backgroundMediaList",
        "commentsCount",
        "createdTime",
        "description",
        "featuredType",
        "following",
        "icon",
        "iconFrame",
        "id",
        "isBot",
        "isPaidSubscriber",
        "isTeamMember",
        "isVerified",
        "mediaList",
        "modifiedTime",
        "nickname",
        "onlineStatus",
        "reputation",
        "role",
        "status",
        "tagList",
        "titles",
        "whoFollows",
        "moodSticker",
        "moodStickerId",
    )
}
PROFILE_FIELDS = dict(
    OWN_FIELDS,
    **{
        k: 1
        for k in (
            "allowanceWriteToPM",
            "allowanceWriteToWall",
            "consecutiveCheckInDays",
            "influencerInfo",
            "lang",
            "mood",
            "purchasedItems",
        )
    },
)
PAGE_FIELDS = dict(PROFILE_FIELDS, frameId=1, extensions=1)
LIVE_FIELDS = dict(OWN_FIELDS, frameId=1, extensions=1)
CHAT_FIELDS = dict(PAGE_FIELDS, chatBubbles=1, bubbleId=1)
CHAT_GLOBAL_FIELDS = {
    k: 1
    for k in (
        "id",
        "tagList",
        "isPaidSubscriber",
        "isTeamMember",
        "isVerified",
        "status",
        "extensions",
        "isBot",
    )
}
