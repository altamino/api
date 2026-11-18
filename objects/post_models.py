"""
Pydantic models for POST route request bodies.

This module provides validated request models for all POST endpoints
that accept JSON data. Using these models will:
1. Automatically validate incoming JSON
2. Prevent NoSQL injection by rejecting unexpected fields
3. Provide clear API documentation
4. Enable type-safe request handling

Usage example:
    @router.post("/some/endpoint")
    @validauth_required
    async def some_endpoint(request: Request, body: SomeRequestModel):
        # body is already validated and typed
        name = body.name
        ...
"""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

# =============================================================================
# Common / Shared Models
# =============================================================================


class EmptyRequest(BaseModel):
    """Empty request body - for endpoints that don't need JSON data."""

    pass


class NdcIdRequest(BaseModel):
    """Request with optional ndcId in body (when not in path)."""

    ndcId: Optional[int] = Field(default=None, ge=0)


# =============================================================================
# AltACM (Community Management) Models
# =============================================================================


class ThemePackRequest(BaseModel):
    """POST /altacm/s/community/x{ndcId}/theme-pack"""

    # No body required - theme pack is applied via path/query params
    pass


class PromoteUserRequest(BaseModel):
    """POST /altacm/s/community/x{ndcId}/user/{userId}/promote"""

    role: int = Field(
        ..., description="Local staff role (100=Leader, 101=Curator, 102=Agent)"
    )

    @field_validator("role")
    @classmethod
    def validate_role(cls, v: int) -> int:
        from objects.types.users import UserRole

        if not UserRole.is_local_staff(v):
            raise ValueError("Invalid local staff role")
        return v


class CreateCommunityRequest(BaseModel):
    """POST /altacm/s/community/create"""

    name: str = Field(..., min_length=1, max_length=100, description="Community name")
    aminoId: str = Field(
        ...,
        min_length=1,
        max_length=50,
        pattern=r"^[a-zA-Z0-9_-]+$",
        description="Unique community identifier",
    )
    lang: str = Field(
        ...,
        min_length=2,
        max_length=5,
        description="Language code (e.g., 'en', 'es', 'pt')",
    )


class EditCommunityRequest(BaseModel):
    """POST /altacm/s/community/x{ndcId}/edit"""

    configuration: Optional[Dict[str, Any]] = Field(
        default_factory=dict, description="Community configuration object"
    )
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    aminoId: Optional[str] = Field(
        default=None, min_length=1, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$"
    )
    lang: Optional[str] = Field(default=None, min_length=2, max_length=5)
    description: Optional[str] = Field(default=None, max_length=5000)
    icon: Optional[str] = Field(default=None, max_length=1000)
    themePack: Optional[Dict[str, Any]] = Field(default=None)


class EditCommunityModulesRequest(BaseModel):
    """POST /altacm/s/community/x{ndcId}/modules"""

    modules: Dict[str, Any] = Field(
        ..., description="Module configuration object", min_length=1
    )


class EditCommunityNavigationRequest(BaseModel):
    """POST /altacm/s/community/x{ndcId}/navigation"""

    navigation: List[Dict[str, Any]] = Field(
        ..., description="Navigation items array", min_length=1, max_length=50
    )


class AddCommunityPageRequest(BaseModel):
    """POST /altacm/s/community/x{ndcId}/page"""

    url: str = Field(..., min_length=1, max_length=2000, description="Page URL")
    title: Optional[str] = Field(default=None, max_length=100)
    content: Optional[str] = Field(default=None, max_length=50000)
    icon: Optional[str] = Field(default=None, max_length=1000)
    keywords: Optional[List[str]] = Field(default_factory=list, max_length=20)


# =============================================================================
# AltTeam (Admin/Staff) Models
# =============================================================================


class LinkTelegramRequest(BaseModel):
    """POST /g/s/altteam/telegram/link"""

    telegramId: int = Field(..., gt=0, description="Telegram user ID")
    aminoId: Optional[str] = Field(default=None, min_length=1, max_length=50)


class UnlinkTelegramRequest(BaseModel):
    """POST /g/s/altteam/telegram/unlink"""

    aminoId: Optional[str] = Field(default=None, min_length=1, max_length=50)


class EditAltTeamMemberRequest(BaseModel):
    """POST /g/s/altteam/{userId}/edit"""

    role: Optional[int] = Field(default=None, description="Global role")
    status: Optional[int] = Field(default=None, description="Account status")
    aminoId: Optional[str] = Field(default=None, min_length=1, max_length=50)
    nickname: Optional[str] = Field(default=None, max_length=100)
    email: Optional[str] = Field(default=None, max_length=255)
    isTeamMember: Optional[bool] = None
    isVerified: Optional[bool] = None


class ResetPasswordRequest(BaseModel):
    """POST /g/s/altteam/reset-password"""

    email: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[^@]+@[^@]+\.[^@]+$"
    )
    identity: Optional[str] = Field(default=None, min_length=1, max_length=255)


class SetUserStatusRequest(BaseModel):
    """POST /g/s/altteam/user-profile/{userId}/status"""

    status: int = Field(..., description="User status code")

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: int) -> int:
        from objects.types.users import UserStatus

        if not UserStatus.is_valid_status(v):
            raise ValueError("Invalid user status")
        return v


class CreateFrameRequest(BaseModel):
    """POST /g/s/altteam/altstore/avatar-frame"""

    resourceUrl: str = Field(
        ..., min_length=1, max_length=2000, description="Frame image URL"
    )
    name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    price: Optional[int] = Field(default=0, ge=0)


class EditFrameRequest(BaseModel):
    """POST /g/s/altteam/altstore/avatar-frame/{frameId}/edit"""

    resourceUrl: Optional[str] = Field(default=None, min_length=1, max_length=2000)
    name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    price: Optional[int] = Field(default=None, ge=0)
    isActive: Optional[bool] = None


class CreateBubbleRequest(BaseModel):
    """POST /g/s/altteam/altstore/chat-bubble"""

    resourceUrl: str = Field(
        ..., min_length=1, max_length=2000, description="Bubble image URL"
    )
    name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    price: Optional[int] = Field(default=0, ge=0)


class EditBubbleRequest(BaseModel):
    """POST /g/s/altteam/altstore/chat-bubble/{bubbleId}/edit"""

    resourceUrl: Optional[str] = Field(default=None, min_length=1, max_length=2000)
    name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    price: Optional[int] = Field(default=None, ge=0)
    isActive: Optional[bool] = None


class DisableToggleRequest(BaseModel):
    """POST /g/s/altteam/mod/{t}/{action}/{objId}"""

    # Body is typically empty for this endpoint
    pass


class DiscoverBannerCreateRequest(BaseModel):
    """POST /g/s/altteam/discover/banners/create"""

    imageUrl: str = Field(..., min_length=1, max_length=2000, pattern=r"^https?://")
    landingUrl: Optional[str] = Field(
        default="", max_length=2000, pattern=r"^https?://"
    )
    deepLink: Optional[str] = Field(default="", max_length=2000)
    segment: Optional[str] = Field(
        default="all", pattern=r"^(all|en|es|pt|ru|ar|tr|id|fr|de|it|pl|ja|ko|zh|hi)$"
    )


class DiscoverBannersReorderRequest(BaseModel):
    """POST /g/s/altteam/discover/banners/reorder"""

    ids: List[str] = Field(..., min_length=1, max_length=100)


class DiscoverBannerEditRequest(BaseModel):
    """POST /g/s/altteam/discover/banners/{banner_id}/edit"""

    imageUrl: Optional[str] = Field(
        default=None, min_length=1, max_length=2000, pattern=r"^https?://"
    )
    landingUrl: Optional[str] = Field(
        default=None, max_length=2000, pattern=r"^https?://"
    )
    deepLink: Optional[str] = Field(default=None, max_length=2000)
    enabled: Optional[bool] = None
    segment: Optional[str] = Field(
        default=None, pattern=r"^(all|en|es|pt|ru|ar|tr|id|fr|de|it|pl|ja|ko|zh|hi)$"
    )


class DiscoverPicksReorderRequest(BaseModel):
    """POST /g/s/altteam/discover/picks/reorder"""

    picks: List[int] = Field(..., min_length=1, max_length=100)


class DiscoverPickSetRequest(BaseModel):
    """POST /g/s/altteam/discover/picks/{ndc_id}/set"""

    selected: bool = Field(default=True)


# =============================================================================
# Amino+ (Membership) Models
# =============================================================================


class SubscribeRequest(BaseModel):
    """POST /g/s/membership/product/subscribe, POST /x{ndcId}/s/membership/product/subscribe"""

    paymentType: int = Field(default=1, description="Payment type (1=coins)")
    sku: Optional[str] = Field(default=None, description="Product SKU")
    productId: Optional[str] = Field(default=None, description="Product ID")
    uid: Optional[str] = Field(
        default=None, description="User ID (must match session or be null)"
    )
    paymentContext: Optional[Dict[str, Any]] = Field(
        default=None, description="Payment context object"
    )

    @field_validator("paymentType")
    @classmethod
    def validate_payment_type(cls, v: int) -> int:
        if v != 1:  # COIN_PAYMENT
            raise ValueError("Only coin payment (type 1) is supported")
        return v

    @field_validator("sku", "productId")
    @classmethod
    def validate_sku(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v != "altamino.amino.plus.coin.monthly":
            raise ValueError("Invalid SKU")
        return v

    @model_validator(mode="after")
    def validate_payment_context(self) -> "SubscribeRequest":
        if self.paymentContext is not None:
            if not isinstance(self.paymentContext, dict):
                raise ValueError("paymentContext must be an object")
            if "transactionId" not in self.paymentContext:
                raise ValueError("paymentContext must contain transactionId")
            if "isAutoRenew" not in self.paymentContext:
                raise ValueError("paymentContext must contain isAutoRenew")
            if not isinstance(self.paymentContext["isAutoRenew"], bool):
                raise ValueError("isAutoRenew must be boolean")
        return self


class ConfigRequest(BaseModel):
    """POST /g/s/membership/config, POST /x{ndcId}/s/membership/config"""

    paymentType: int = Field(default=1)
    paymentContext: Optional[Dict[str, Any]] = Field(default=None)

    @field_validator("paymentType")
    @classmethod
    def validate_payment_type(cls, v: int) -> int:
        if v != 1:
            raise ValueError("Only coin payment (type 1) is supported")
        return v

    @field_validator("paymentContext")
    @classmethod
    def validate_payment_context(
        cls, v: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        if v is not None:
            if not isinstance(v, dict):
                raise ValueError("paymentContext must be an object")
            if "isAutoRenew" not in v:
                raise ValueError("paymentContext must contain isAutoRenew")
            if not isinstance(v["isAutoRenew"], bool):
                raise ValueError("isAutoRenew must be boolean")
        return v


class PreSubscribeRequest(BaseModel):
    """POST /g/s/membership/product/pre-subscribe, POST /x{ndcId}/s/membership/product/pre-subscribe"""

    # Google Play billing not configured - always returns error
    pass


# =============================================================================
# Blog Categories Models
# =============================================================================


class ReorderBlogCategoriesRequest(BaseModel):
    """POST /x{ndcId}/s/blog-category/position"""

    blogCategoryIdList: List[str] = Field(..., min_length=1, max_length=500)


class BlogCategoryFields(BaseModel):
    """Fields for creating/editing a blog category"""

    label: Optional[str] = Field(default=None, min_length=1, max_length=100)
    content: Optional[str] = Field(default=None, max_length=10000)
    icon: Optional[str] = Field(default=None, max_length=1000)
    type: Optional[Literal[0, 1]] = None
    status: Optional[Literal[0, 9]] = None


class SaveBlogCategoryRequest(BlogCategoryFields):
    """POST /x{ndcId}/s/blog-category, POST /x{ndcId}/s/blog-category/{categoryId}"""

    pass


class SetPostCategoriesRequest(BaseModel):
    """POST /x{ndcId}/s/blog/{blogId}/blog-category"""

    taggedBlogCategoryIdList: Optional[List[str]] = Field(default=None, max_length=10)


# =============================================================================
# Bookmarks Models
# =============================================================================


class AddBookmarkRequest(BaseModel):
    """POST /g/s/bookmark, POST /x{ndcId}/s/bookmark"""

    objectId: str = Field(..., min_length=1, max_length=128)
    objectType: int = Field(default=1, ge=1, le=2, description="1=blog, 2=wiki")
    ndcId: Optional[int] = Field(default=None, ge=0)


# =============================================================================
# Catalog Models
# =============================================================================


class CategoryFields(BaseModel):
    """Fields for catalog category"""

    label: Optional[str] = Field(default=None, min_length=1, max_length=100)
    title: Optional[str] = Field(default=None, min_length=1, max_length=100)
    content: Optional[str] = Field(default=None, max_length=5000)
    icon: Optional[str] = Field(default=None, max_length=1000)
    mediaList: Optional[List[Dict[str, Any]]] = Field(default=None, max_length=20)
    parentCategoryId: Optional[str] = Field(default=None, max_length=128)


class CreateCategoryRequest(CategoryFields):
    """POST /x{ndcId}/s/item-category"""

    pass


class EditCategoryRequest(CategoryFields):
    """POST /x{ndcId}/s/item-category/{categoryId}"""

    pass


class BatchDeleteItemsRequest(BaseModel):
    """POST /x{ndcId}/s/item/{itemId}/batch-delete"""

    itemIdList: Optional[List[str]] = Field(default=None, max_length=100)
    sourceUid: Optional[str] = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_ids(self) -> "BatchDeleteItemsRequest":
        if self.itemIdList is None and self.sourceUid is None:
            raise ValueError("Either itemIdList or sourceUid must be provided")
        return self


class RemoveItemsFromCategoryRequest(BaseModel):
    """POST /x{ndcId}/s/item-category/{categoryId}/item-remove"""

    itemIdList: Optional[List[str]] = Field(default=None, max_length=100)
    sourceUid: Optional[str] = Field(default=None, max_length=128)


class TagItemRequest(BaseModel):
    """POST /x{ndcId}/s/item/{itemId}/tag"""

    destinationUid: Optional[str] = Field(default=None, max_length=128)
    categoryIdList: Optional[List[str]] = Field(default=None, max_length=50)
    itemIdList: Optional[List[str]] = Field(default=None, max_length=100)


class ForkItemRequest(BaseModel):
    """POST /x{ndcId}/s/item/{itemId}/fork"""

    # No body required for fork
    pass


class ReorderCategoriesRequest(BaseModel):
    """POST /x{ndcId}/s/item-category/{categoryId}/position"""

    categoryIdList: List[str] = Field(..., min_length=1, max_length=500)


class ReorderCategoryItemsRequest(BaseModel):
    """POST /x{ndcId}/s/item-category/{categoryId}/item-position"""

    itemIdList: List[str] = Field(..., min_length=1, max_length=500)


class MoveCategoryItemsRequest(BaseModel):
    """POST /x{ndcId}/s/item-category/{categoryId}/item-move"""

    itemIdList: List[str] = Field(..., min_length=1, max_length=100)
    destinationCategoryId: str = Field(..., min_length=1, max_length=128)


class ReorderMyItemsRequest(BaseModel):
    """POST /x{ndcId}/s/item/reorder"""

    itemIdList: List[str] = Field(..., min_length=1, max_length=500)


class SetItemContributorsRequest(BaseModel):
    """POST /x{ndcId}/s/item/{itemId}/contributors"""

    contributorUidList: List[str] = Field(..., min_length=0, max_length=50)


class SubmitToCatalogRequest(BaseModel):
    """POST /x{ndcId}/s/knowledge-base-request"""

    itemId: str = Field(..., min_length=1, max_length=128)
    message: Optional[str] = Field(default="", max_length=2000)


class ReviewRequestRequest(BaseModel):
    """POST /x{ndcId}/s/knowledge-base-request/{requestId}/approve, POST /x{ndcId}/s/knowledge-base-request/{requestId}/reject"""

    destinationCategoryIdList: Optional[List[str]] = Field(default=None, max_length=50)
    responseMessage: Optional[str] = Field(default="", max_length=2000)
    message: Optional[str] = Field(default="", max_length=2000)


# =============================================================================
# Chats Models
# =============================================================================


class VVChatPermissionRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/vvchat-permission, POST /x{ndcId}/s/chat/thread/{chatId}/vvchat-permission"""

    vvChatJoinType: int = Field(default=1, ge=1, le=3)


class ChatApplyBubbleRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId} with chatId=apply-bubble"""

    bubbleId: Optional[str] = Field(default=None, max_length=128)
    threadId: Optional[str] = Field(default=None, max_length=128)
    applyToAll: int = Field(default=0, ge=0, le=1)


class EditChatRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}, POST /x{ndcId}/s/chat/thread/{chatId}"""

    content: Optional[str] = Field(default=None, max_length=5000)
    title: Optional[str] = Field(default=None, max_length=100)
    icon: Optional[str] = Field(default=None, max_length=1000)
    extensions: Optional[Dict[str, Any]] = Field(default_factory=dict)


class EditBackgroundChatRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/member/{uid}/background, POST /x{ndcId}/s/chat/thread/{chatId}/member/{uid}/background"""

    media: Optional[List[Any]] = Field(default=None)
    mediaUploadValue: Optional[str] = Field(default=None)


class CreateChatRequest(BaseModel):
    """POST /g/s/chat/thread, POST /x{ndcId}/s/chat/thread"""

    type: int = Field(
        ...,
        ge=0,
        le=3,
        description="Chat type: 0=public, 1=private, 2=private-group, 3=...",
    )
    inviteeUids: Optional[List[str]] = Field(default_factory=list, max_length=100)
    title: Optional[str] = Field(default="Unnamed chat", max_length=100)
    content: Optional[str] = Field(default="", max_length=5000)
    icon: Optional[str] = Field(default=None, max_length=1000)
    extensions: Optional[Dict[str, Any]] = Field(default_factory=dict)
    initialMessageContent: Optional[str] = Field(default=None, max_length=5000)

    @model_validator(mode="after")
    def validate_invitees(self) -> "CreateChatRequest":
        from objects.chats import ChatType

        if self.type == ChatType.Private:
            if not self.inviteeUids or len(self.inviteeUids) != 1:
                raise ValueError("Private chat requires exactly 1 invitee")
        elif self.type == ChatType.PrivateGroup:
            if not self.inviteeUids:
                raise ValueError("Private group chat requires at least 1 invitee")
        return self


class SendMessageRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/message, POST /x{ndcId}/s/chat/thread/{chatId}/message"""

    type: int = Field(..., description="Message type")
    content: Optional[str] = Field(default=None, max_length=5000)
    mediaType: int = Field(default=0)
    mediaUploadValue: Optional[str] = Field(default=None)
    stickerId: Optional[str] = Field(default=None, max_length=128)
    clientRefId: int = Field(default=0)
    extensions: Optional[Dict[str, Any]] = Field(default_factory=dict)
    replyMessageId: Optional[str] = Field(default=None, max_length=128)

    @field_validator("type")
    @classmethod
    def validate_type(cls, v: int) -> int:
        allowed = [0, 2, 3] + list(range(52, 61))  # CALL_STATE_MESSAGE_TYPES
        if v not in allowed:
            raise ValueError(f"Invalid message type: {v}")
        return v

    @model_validator(mode="after")
    def validate_media(self) -> "SendMessageRequest":
        is_call_state = self.type in range(52, 61)
        if not is_call_state:
            if self.mediaType and self.mediaType != 113 and not self.mediaUploadValue:
                raise ValueError("mediaUploadValue required for media messages")
            if self.mediaType == 103 and self.type != 0:
                raise ValueError("YouTube links only allowed for text messages")
            if self.mediaType == 110 and self.type != 2:
                raise ValueError("Audio only allowed for type 2")
            if self.type != 0 and self.content is not None:
                raise ValueError("Content only allowed for text messages (type 0)")
            if self.type == 3 and not isinstance(self.stickerId, str):
                raise ValueError("stickerId required for sticker messages")
            if (
                self.type == 0
                and self.mediaType == 0
                and not isinstance(self.content, str)
            ):
                raise ValueError("Content must be string for text messages")
        return self


class DeleteMessageRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/message/{messageId}/{admin}, POST /x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/{admin}"""

    admin: Literal["delete", "admin"] = Field(..., description="Delete mode")


class EditMessageRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/message/{messageId}, POST /x{ndcId}/s/chat/thread/{chatId}/message/{messageId}"""

    content: Optional[str] = Field(default=None, max_length=5000)
    extensions: Optional[Dict[str, Any]] = Field(default_factory=dict)


class SetCohostsRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/co-host, POST /x{ndcId}/s/chat/thread/{chatId}/co-host"""

    cohostsIds: List[str] = Field(..., min_length=1, max_length=10)


class TransferHostRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/transfer-organizer, POST /x{ndcId}/s/chat/thread/{chatId}/transfer-organizer"""

    newHostId: str = Field(..., min_length=1, max_length=128)


class TipChatRequest(BaseModel):
    """POST /x{ndcId}/s/chat/thread/{chatId}/tipping, POST /g/s/chat/thread/{chatId}/tipping"""

    coins: int = Field(..., gt=0, le=10000)
    message: Optional[str] = Field(default="", max_length=200)
    transactionId: Optional[str] = Field(default=None, max_length=128)


class InviteToChatRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/member/invite, POST /x{ndcId}/s/chat/thread/{chatId}/member/invite"""

    uids: List[str] = Field(..., min_length=1, max_length=100)


class JoinChatRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/member/{userId}, POST /x{ndcId}/s/chat/thread/{chatId}/member/{userId}"""

    # Body typically empty for join
    pass


class LeaveChatRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/member/{userId} (DELETE)"""

    pass


class MarkAsReadRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/mark-as-read, POST /x{ndcId}/s/chat/thread/{chatId}/mark-as-read"""

    messageId: Optional[str] = Field(default=None, max_length=128)


class ToggleThingsRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/{parameter}/{mode}, POST /x{ndcId}/s/chat/thread/{chatId}/{parameter}/{mode}"""

    # Body typically empty
    pass


class ChatAlertOptionsRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/member/{userId}/alert, POST /x{ndcId}/s/chat/thread/{chatId}/member/{userId}/alert"""

    alertOption: int = Field(..., ge=1, le=3)


class PinChatRequest(BaseModel):
    """POST /g/s/chat/thread/{chatId}/pin, POST /x{ndcId}/s/chat/thread/{chatId}/pin"""

    # Body typically empty
    pass


# =============================================================================
# Comments Models
# =============================================================================


class PostCommentRequest(BaseModel):
    """POST /g/s/blog/{blogId}/comment, POST /x{ndcId}/s/blog/{blogId}/comment, etc."""

    content: str = Field(..., min_length=1, max_length=5000)
    mediaType: int = Field(default=0)
    mediaUploadValue: Optional[str] = Field(default=None)
    stickerId: Optional[str] = Field(default=None, max_length=128)
    extensions: Optional[Dict[str, Any]] = Field(default_factory=dict)
    replyToCommentId: Optional[str] = Field(default=None, max_length=128)


class VoteCommentRequest(BaseModel):
    """POST /g/s/blog/{blogId}/comment/{commentId}/vote, etc."""

    vote: int = Field(..., ge=-1, le=1, description="-1=downvote, 0=remove, 1=upvote")


# =============================================================================
# Communities Models
# =============================================================================


class JoinCommunityRequest(BaseModel):
    """POST /x{ndcId}/s/community/join"""

    # No body required
    pass


class LeaveCommunityRequest(BaseModel):
    """POST /x{ndcId}/s/community/leave"""

    # No body required
    pass


class ReorderFeaturedUsersRequest(BaseModel):
    """POST /x{ndcId}/s/user-profile/featured/reorder"""

    uidList: List[str] = Field(..., min_length=1, max_length=100)
    timestamp: Optional[int] = Field(
        default=None, description="Base timestamp in milliseconds"
    )


class ReorderCommunitiesRequest(BaseModel):
    """POST /g/s/community/joined/reorder"""

    ndcIdList: List[int] = Field(..., min_length=1, max_length=100)


class CountUserActiveTimeRequest(BaseModel):
    """POST /x{ndcId}/s/community/stats/user-active-time"""

    userActiveTimeChunkList: List[Dict[str, Any]] = Field(default_factory=list)


class StickerCreatableCheckRequest(BaseModel):
    """POST /g/s/sticker-collection/creatable-check, POST /x{ndcId}/s/sticker-collection/creatable-check"""

    # Body varies - typically empty or has check parameters
    pass


class CreateStickerCollectionRequest(BaseModel):
    """POST /g/s/sticker-collection, POST /x{ndcId}/s/sticker-collection"""

    name: str = Field(..., min_length=1, max_length=100)
    description: Optional[str] = Field(default="", max_length=500)
    icon: Optional[str] = Field(default=None, max_length=1000)
    stickers: Optional[List[Dict[str, Any]]] = Field(
        default_factory=list, max_length=100
    )


class EditStickerCollectionRequest(BaseModel):
    """POST /g/s/sticker-collection/{collectionId}, POST /x{ndcId}/s/sticker-collection/{collectionId}"""

    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    icon: Optional[str] = Field(default=None, max_length=1000)
    status: Optional[int] = Field(default=None, ge=0, le=9)


class ActivateStickerCollectionRequest(BaseModel):
    """POST /g/s/sticker-collection/{collectionId}/activate, POST /x{ndcId}/s/sticker-collection/{collectionId}/activate"""

    pass


class DeactivateStickerCollectionRequest(BaseModel):
    """POST /g/s/sticker-collection/{collectionId}/deactivate, POST /x{ndcId}/s/sticker-collection/{collectionId}/deactivate"""

    pass


class TippingRequest(BaseModel):
    """POST /x{ndcId}/s/tipping, POST /g/s/blog/tipping"""

    coins: int = Field(..., gt=0, le=10000)
    objectId: str = Field(..., min_length=1, max_length=128)
    objectType: int = Field(..., ge=1, le=2)
    message: Optional[str] = Field(default="", max_length=200)
    transactionId: Optional[str] = Field(default=None, max_length=128)


# =============================================================================
# Configurations Models
# =============================================================================


class SafeBrowsingRequest(BaseModel):
    """POST /g/s/safe-browsing, POST /x{ndcId}/s/safe-browsing"""

    url: str = Field(..., min_length=1, max_length=2000, pattern=r"^https?://")


class ClientConfigRequest(BaseModel):
    """POST /g/s/client-config"""

    config: Dict[str, Any] = Field(..., description="Client configuration object")


# =============================================================================
# Fan Clubs Models
# =============================================================================


class CreatorConfigRequest(BaseModel):
    """POST /x{ndcId}/s/influencer/creator-config"""

    config: Dict[str, Any] = Field(..., description="Creator configuration")


class InfluencerActionRequest(BaseModel):
    """POST /x{ndcId}/s/influencer/{creatorUid}"""

    action: str = Field(..., pattern=r"^(subscribe|unsubscribe|config)$")
    config: Optional[Dict[str, Any]] = None


class SubscribeInfluencerRequest(BaseModel):
    """POST /x{ndcId}/s/influencer/{creatorUid}/subscribe"""

    tier: Optional[int] = Field(default=1, ge=1, le=3)


class InfluencerConfigRequest(BaseModel):
    """POST /x{ndcId}/s/influencer/{creatorUid}/config"""

    config: Dict[str, Any] = Field(..., description="Influencer configuration")


# =============================================================================
# Flag Center Models
# =============================================================================


class FlagRequest(BaseModel):
    """POST /g/s/g-flag, POST /x{ndcId}/s/flag"""

    objectId: str = Field(..., min_length=1, max_length=128)
    objectType: int = Field(..., ge=1, le=10)
    reason: int = Field(..., ge=1, le=20)
    note: Optional[str] = Field(default="", max_length=500)


class ResolveFlagRequest(BaseModel):
    """POST /x{ndcId}/s/flag/target-object/{objectId}/resolved"""

    resolution: str = Field(..., pattern=r"^(keep|remove|warn)$")
    note: Optional[str] = Field(default="", max_length=500)


# =============================================================================
# Links Models
# =============================================================================


class LinkResolutionRequest(BaseModel):
    """POST /g/s/link-resolution, POST /g/s-x{ndcId}/link-resolution, POST /x{ndcId}/s/link-resolution"""

    link: str = Field(..., min_length=1, max_length=2000, pattern=r"^https?://")


class LinkTranslationRequest(BaseModel):
    """POST /g/s/link-translation, POST /g/s-x{ndcId}/link-translation, POST /x{ndcId}/s/link-translation"""

    link: str = Field(..., min_length=1, max_length=2000, pattern=r"^https?://")
    targetLang: Optional[str] = Field(default="en", min_length=2, max_length=5)


# =============================================================================
# Logregin (Auth) Models
# =============================================================================


class VerifyPasswordRequest(BaseModel):
    """POST /g/s/auth/verify-password"""

    email: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[^@]+@[^@]+\.[^@]+$"
    )
    password: str = Field(..., min_length=1, max_length=128)
    deviceId: Optional[str] = Field(default=None, max_length=128)


class ChangePasswordRequest(BaseModel):
    """POST /g/s/auth/change-password"""

    email: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[^@]+@[^@]+\.[^@]+$"
    )
    oldPassword: str = Field(..., min_length=1, max_length=128)
    newPassword: str = Field(..., min_length=1, max_length=128)
    deviceId: Optional[str] = Field(default=None, max_length=128)


class RequestSecurityValidationRequest(BaseModel):
    """POST /g/s/auth/request-security-validation"""

    email: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[^@]+@[^@]+\.[^@]+$"
    )
    deviceId: Optional[str] = Field(default=None, max_length=128)
    validationType: Optional[int] = Field(default=1, ge=1, le=3)


class CheckSecurityValidationRequest(BaseModel):
    """POST /g/s/auth/check-security-validation"""

    email: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[^@]+@[^@]+\.[^@]+$"
    )
    code: str = Field(..., min_length=1, max_length=10)
    deviceId: Optional[str] = Field(default=None, max_length=128)


class OTPConfirmRequest(BaseModel):
    """POST /g/s/auth/otp/confirm"""

    email: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[^@]+@[^@]+\.[^@]+$"
    )
    code: str = Field(..., min_length=1, max_length=10)
    deviceId: Optional[str] = Field(default=None, max_length=128)


class RegisterRequest(BaseModel):
    """POST /g/s/auth/register"""

    email: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[^@]+@[^@]+\.[^@]+$"
    )
    password: str = Field(..., min_length=1, max_length=128)
    aminoId: str = Field(..., min_length=1, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$")
    nickname: str = Field(..., min_length=1, max_length=100)
    deviceId: Optional[str] = Field(default=None, max_length=128)
    lang: Optional[str] = Field(default="en", min_length=2, max_length=5)
    secret: Optional[str] = Field(default=None, max_length=128)


class RegisterCheckRequest(BaseModel):
    """POST /g/s/auth/register-check"""

    email: Optional[str] = Field(default=None, max_length=255)
    aminoId: Optional[str] = Field(default=None, max_length=50)
    nickname: Optional[str] = Field(default=None, max_length=100)


class LoginRequest(BaseModel):
    """POST /g/s/auth/login"""

    email: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[^@]+@[^@]+\.[^@]+$"
    )
    password: str = Field(..., min_length=1, max_length=128)
    deviceId: Optional[str] = Field(default=None, max_length=128)
    secret: Optional[str] = Field(default=None, max_length=128)
    validationCode: Optional[str] = Field(default=None, max_length=10)


class LogoutRequest(BaseModel):
    """POST /g/s/auth/logout"""

    deviceId: Optional[str] = Field(default=None, max_length=128)


class DeviceRequest(BaseModel):
    """POST /g/s/device, POST /x{ndcId}/s/device"""

    deviceId: str = Field(..., min_length=1, max_length=128)
    deviceType: Optional[int] = Field(default=1, ge=1, le=3)
    pushToken: Optional[str] = Field(default=None, max_length=500)
    appVersion: Optional[str] = Field(default=None, max_length=50)
    clientType: Optional[int] = Field(default=100, ge=100, le=200)


# =============================================================================
# Moderation Tools Models
# =============================================================================


class BanUserRequest(BaseModel):
    """POST /g/s/user-profile/{uid}/ban, POST /x{ndcId}/s/user-profile/{uid}/ban"""

    reason: str = Field(..., min_length=1, max_length=500)
    duration: Optional[int] = Field(
        default=None, ge=0, description="Ban duration in seconds, null=permanent"
    )
    note: Optional[str] = Field(default="", max_length=500)


class UnbanUserRequest(BaseModel):
    """POST /g/s/user-profile/{uid}/unban, POST /x{ndcId}/s/user-profile/{uid}/unban"""

    pass


class AdminActionRequest(BaseModel):
    """POST /x{ndcId}/s/{object_type}/{object_id}/admin, etc."""

    action: str = Field(
        ..., pattern=r"^(hide|unhide|delete|restore|pin|unpin|feature|unfeature)$"
    )
    reason: Optional[str] = Field(default="", max_length=500)


class CreateNoticeRequest(BaseModel):
    """POST /x{ndcId}/s/notice, POST /g/s/notice"""

    title: str = Field(..., min_length=1, max_length=100)
    content: str = Field(..., min_length=1, max_length=5000)
    targetType: int = Field(..., ge=1, le=3)
    targetIds: Optional[List[str]] = Field(default=None, max_length=1000)


# =============================================================================
# Notification Models
# =============================================================================


class NotificationCheckedRequest(BaseModel):
    """POST /g/s/notification/checked, POST /x{ndcId}/s/notification/checked"""

    notificationIds: List[str] = Field(..., min_length=1, max_length=100)


# =============================================================================
# Personal Stickers Models
# =============================================================================


class SaveStickerAsRequest(BaseModel):
    """POST /g/s/sticker/save-as, POST /x{ndcId}/s/sticker/save-as"""

    stickerId: str = Field(..., min_length=1, max_length=128)
    collectionId: Optional[str] = Field(default=None, max_length=128)


class AddStickersToCollectionRequest(BaseModel):
    """POST /g/s/sticker-collection/{collectionId}/stickers, POST /x{ndcId}/s/sticker-collection/{collectionId}/stickers"""

    stickers: List[Dict[str, Any]] = Field(..., min_length=1, max_length=50)


class BatchDeleteStickersRequest(BaseModel):
    """POST /g/s/sticker-collection/{collectionId}/stickers/batch-delete, POST /x{ndcId}/s/sticker-collection/{collectionId}/stickers/batch-delete"""

    stickerIds: List[str] = Field(..., min_length=1, max_length=100)


# =============================================================================
# Profile Models
# =============================================================================


class ChangeAminoIdRequest(BaseModel):
    """POST /g/s/account/change-amino-id"""

    aminoId: str = Field(..., min_length=1, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$")
    password: Optional[str] = Field(default=None, min_length=1, max_length=128)


class CommunityGeneralCheckRequest(BaseModel):
    """POST /x{ndcId}/s/community/general-check"""

    # No body required
    pass


class DailyRewardRequest(BaseModel):
    """POST /g/s/wallet/daily-reward"""

    # No body required
    pass


class CheckInRequest(BaseModel):
    """POST /x{ndcId}/s/check-in"""

    # No body required
    pass


class CheckInLotteryRequest(BaseModel):
    """POST /g/s/check-in/lottery, POST /x{ndcId}/s/check-in/lottery"""

    # No body required
    pass


class CheckInRepairRequest(BaseModel):
    """POST /g/s/check-in/repair, POST /x{ndcId}/s/check-in/repair"""

    # Body optional
    pass


class UserProfileMemberRequest(BaseModel):
    """POST /g/s/user-profile/{uid}/member, POST /x{ndcId}/s/user-profile/{uid}/member"""

    # No body required
    pass


class UserProfilePushRequest(BaseModel):
    """POST /x{ndcId}/s/user-profile/push, POST /g/s/user-profile/push"""

    pushEnabled: bool = Field(default=True)
    pushExtensions: Optional[Dict[str, Any]] = Field(default_factory=dict)


class EditUserProfileRequest(BaseModel):
    """POST /g/s/user-profile/{uid}, POST /x{ndcId}/s/user-profile/{uid}, POST /g/s/account/{uid}, POST /x{ndcId}/s/account/{uid}"""

    nickname: Optional[str] = Field(default=None, min_length=1, max_length=100)
    content: Optional[str] = Field(default=None, max_length=5000)
    aminoId: Optional[str] = Field(
        default=None, min_length=1, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$"
    )
    icon: Optional[str] = Field(default=None, max_length=1000)
    backgroundColor: Optional[str] = Field(default=None, max_length=20)
    backgroundMediaList: Optional[List[Dict[str, Any]]] = Field(
        default=None, max_length=10
    )
    extensions: Optional[Dict[str, Any]] = Field(default_factory=dict)
    frameId: Optional[str] = Field(default=None, max_length=128)
    bubbleId: Optional[str] = Field(default=None, max_length=128)
    tagList: Optional[List[str]] = Field(default=None, max_length=20)
    titles: Optional[List[str]] = Field(default=None, max_length=10)
    allowanceWriteToWall: Optional[int] = Field(default=None, ge=1, le=3)
    allowanceWriteToPM: Optional[int] = Field(default=None, ge=1, le=3)
    mood: Optional[str] = Field(default=None, max_length=128)
    moodStickerId: Optional[str] = Field(default=None, max_length=128)


class OnlineStatusRequest(BaseModel):
    """POST /x{ndcId}/s/user-profile/{uid}/online-status"""

    onlineStatus: int = Field(..., ge=1, le=2)


class BlockUserRequest(BaseModel):
    """POST /x{ndcId}/s/block/{userId}, POST /g/s/block/{userId}"""

    # No body required
    pass


# =============================================================================
# Reactions Models
# =============================================================================


class AddReactionRequest(BaseModel):
    """POST /x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/reaction"""

    reactionId: str = Field(..., min_length=1, max_length=50)


class BlogReactionRequest(BaseModel):
    """POST /x{ndcId}/s/blog/{blogId}/reaction"""

    reactionId: str = Field(..., min_length=1, max_length=50)


# =============================================================================
# Shared Folder Models
# =============================================================================


class SharedFolderUploadRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/upload"""

    fileName: str = Field(..., min_length=1, max_length=255)
    fileSize: int = Field(..., gt=0)
    fileType: str = Field(..., min_length=1, max_length=100)
    folderId: Optional[str] = Field(default=None, max_length=128)
    content: str = Field(..., description="Base64 encoded file content")


class SharedFolderFilesRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/files"""

    folderId: Optional[str] = Field(default=None, max_length=128)
    start: int = Field(default=0, ge=0)
    size: int = Field(default=20, ge=1, le=100)


class BatchDeleteFilesRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/files/batch-delete"""

    fileIds: List[str] = Field(..., min_length=1, max_length=100)


class EditFileTitleRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/files/{fileId}/title"""

    title: str = Field(..., min_length=1, max_length=255)


class CreateFolderRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/folders"""

    name: str = Field(..., min_length=1, max_length=100)
    parentId: Optional[str] = Field(default=None, max_length=128)


class ReorderFoldersRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/folders/reorder"""

    folderIds: List[str] = Field(..., min_length=1, max_length=100)


class EditFolderRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/folders/{folderId}"""

    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    parentId: Optional[str] = Field(default=None, max_length=128)


class DeleteFolderRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/folders/{folderId}/delete"""

    # No body required
    pass


class AddFilesToFolderRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/folders/{folderId}/files"""

    fileIds: List[str] = Field(..., min_length=1, max_length=100)


class VoteFileRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/files/{fileId}/vote"""

    vote: int = Field(..., ge=-1, le=1)


class CommentFileRequest(BaseModel):
    """POST /x{ndcId}/s/shared-folder/files/{fileId}/comment"""

    content: str = Field(..., min_length=1, max_length=5000)
    replyToCommentId: Optional[str] = Field(default=None, max_length=128)


# =============================================================================
# Store Models
# =============================================================================


class ApplyAvatarFrameRequest(BaseModel):
    """POST /g/s/avatar-frame/apply, POST /x{ndcId}/s/avatar-frame/apply"""

    frameId: str = Field(..., min_length=1, max_length=128)


class StorePurchaseRequest(BaseModel):
    """POST /x{ndcId}/s/store/purchase, POST /g/s/store/purchase"""

    objectId: str = Field(..., min_length=1, max_length=128)
    objectType: int = Field(..., ge=1, le=10)
    transactionId: Optional[str] = Field(default=None, max_length=128)
    paymentContext: Optional[Dict[str, Any]] = Field(default=None)


class ShareRequestsRequest(BaseModel):
    """POST /x{ndcId}/s/store/share-requests, POST /g/s/store/share-requests"""

    objectId: str = Field(..., min_length=1, max_length=128)
    objectType: int = Field(..., ge=1, le=10)
    targetUids: List[str] = Field(..., min_length=1, max_length=100)


# =============================================================================
# Turtle (Rate Limiting) Models
# =============================================================================


class TurtleValidateRequest(BaseModel):
    """POST /turtle/validate, POST /turtle/validate/{why}"""

    challenge: Optional[str] = Field(default=None, max_length=500)
    response: Optional[str] = Field(default=None, max_length=500)


# =============================================================================
# Upload Media Models
# =============================================================================


class MediaUploadRequest(BaseModel):
    """POST /g/s/media/upload, POST /x{ndcId}/s/media/upload, etc."""

    # Media uploads are typically multipart/form-data, not JSON
    # This model is for JSON metadata if needed
    target: Optional[str] = Field(default=None, max_length=50)
    mediaType: Optional[int] = Field(default=None, ge=0, le=200)


# =============================================================================
# Blog Models


class PostBlogRequest(BaseModel):
    """POST /g/s/blog, POST /x{ndcId}/s/blog, POST /x{ndcId}/s/item"""

    type: int = Field(..., ge=0, le=10)
    title: Optional[str] = Field(default=None, max_length=500)
    label: Optional[str] = Field(default=None, max_length=500)
    content: Optional[str] = Field(default=None, max_length=100000)
    mediaList: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    extensions: Optional[Dict[str, Any]] = Field(default_factory=dict)
    taggedBlogCategoryIdList: Optional[List[str]] = Field(default=None)
    polloptList: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    quizQuestionList: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    durationInDays: Optional[int] = Field(default=None, ge=1, le=365)


class EditBlogRequest(BaseModel):
    """POST /g/s/blog/{blogId}, POST /x{ndcId}/s/blog/{blogId}, POST /x{ndcId}/s/item/{blogId}"""

    title: Optional[str] = Field(default=None, max_length=500)
    label: Optional[str] = Field(default=None, max_length=500)
    content: Optional[str] = Field(default=None, max_length=100000)
    mediaList: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    taggedBlogCategoryIdList: Optional[List[str]] = Field(default=None)
    extensions: Optional[Dict[str, Any]] = Field(default_factory=dict)


class VoteBlogRequest(BaseModel):
    """POST /g/s/blog/{blogId}/vote, POST /x{ndcId}/s/blog/{blogId}/vote, etc."""

    value: int = Field(default=4, ge=-1, le=4)


class TipBlogRequest(BaseModel):
    """POST /g/s/blog/{blogId}/tipping, POST /x{ndcId}/s/blog/{blogId}/tipping"""

    coins: float = Field(..., ge=1, le=500)


class SubmitQuizResultRequest(BaseModel):
    """POST /g/s/blog/{blogId}/quiz/result, POST /x{ndcId}/s/blog/{blogId}/quiz/result"""

    mode: int = Field(default=0, ge=0, le=1)
    quizAnswerList: List[Dict[str, Any]] = Field(default_factory=list)


class VotePollOptionRequest(BaseModel):
    """POST /g/s/blog/{blogId}/poll/option/{optionId}/vote, POST /x{ndcId}/s/blog/{blogId}/poll/option/{optionId}/vote"""

    value: int = Field(default=1, ge=-1, le=1)


class AddPollOptionRequest(BaseModel):
    """POST /g/s/blog/{blogId}/poll/option, POST /x{ndcId}/s/blog/{blogId}/poll/option"""

    title: str = Field(..., min_length=1, max_length=200)
    type: int = Field(default=0, ge=0, le=10)
    mediaList: Optional[List[Dict[str, Any]]] = Field(default_factory=list)


class ReorderFeaturedBlogsRequest(BaseModel):
    """POST /x{ndcId}/s/feed/featured/reorder"""

    objectIdList: List[str] = Field(default_factory=list)
    timestamp: Optional[int] = Field(default=None, ge=0)


# Model Registry - Maps route paths to request models
# =============================================================================

# This dictionary maps route patterns to their corresponding Pydantic models
# Use this to automatically validate requests in middleware or route handlers
ROUTE_MODELS: Dict[str, type[BaseModel]] = {
    # AltACM
    "/altacm/s/community/x{ndcId}/user/{userId}/promote": PromoteUserRequest,
    "/altacm/s/community/create": CreateCommunityRequest,
    "/altacm/s/community/x{ndcId}/edit": EditCommunityRequest,
    "/altacm/s/community/x{ndcId}/modules": EditCommunityModulesRequest,
    "/altacm/s/community/x{ndcId}/navigation": EditCommunityNavigationRequest,
    "/altacm/s/community/x{ndcId}/page": AddCommunityPageRequest,
    # AltTeam
    "/g/s/altteam/telegram/link": LinkTelegramRequest,
    "/g/s/altteam/telegram/unlink": UnlinkTelegramRequest,
    "/g/s/altteam/{userId}/edit": EditAltTeamMemberRequest,
    "/g/s/altteam/reset-password": ResetPasswordRequest,
    "/g/s/altteam/user-profile/{userId}/status": SetUserStatusRequest,
    "/g/s/altteam/altstore/avatar-frame": CreateFrameRequest,
    "/g/s/altteam/altstore/avatar-frame/{frameId}/edit": EditFrameRequest,
    "/g/s/altteam/altstore/chat-bubble": CreateBubbleRequest,
    "/g/s/altteam/altstore/chat-bubble/{bubbleId}/edit": EditBubbleRequest,
    "/g/s/altteam/mod/{t}/{action}/{objId}": DisableToggleRequest,
    "/g/s/altteam/discover/banners/create": DiscoverBannerCreateRequest,
    "/g/s/altteam/discover/banners/reorder": DiscoverBannersReorderRequest,
    "/g/s/altteam/discover/banners/{banner_id}/edit": DiscoverBannerEditRequest,
    "/g/s/altteam/discover/picks/reorder": DiscoverPicksReorderRequest,
    "/g/s/altteam/discover/picks/{ndc_id}/set": DiscoverPickSetRequest,
    # Amino+
    "/g/s/membership/product/subscribe": SubscribeRequest,
    "/x{ndcId}/s/membership/product/subscribe": SubscribeRequest,
    "/g/s/membership/config": ConfigRequest,
    "/x{ndcId}/s/membership/config": ConfigRequest,
    "/g/s/membership/product/pre-subscribe": PreSubscribeRequest,
    "/x{ndcId}/s/membership/product/pre-subscribe": PreSubscribeRequest,
    # Blog Categories
    "/x{ndcId}/s/blog-category/position": ReorderBlogCategoriesRequest,
    "/x{ndcId}/s/blog-category": SaveBlogCategoryRequest,
    "/x{ndcId}/s/blog-category/{categoryId}": SaveBlogCategoryRequest,
    "/x{ndcId}/s/blog/{blogId}/blog-category": SetPostCategoriesRequest,
    # Blogs
    "/g/s/blog": PostBlogRequest,
    "/x{ndcId}/s/blog": PostBlogRequest,
    "/x{ndcId}/s/item": PostBlogRequest,
    "/g/s/blog/{blogId}": EditBlogRequest,
    "/x{ndcId}/s/blog/{blogId}": EditBlogRequest,
    "/x{ndcId}/s/item/{blogId}": EditBlogRequest,
    "/g/s/blog/{blogId}/vote": VoteBlogRequest,
    "/g/s/item/{blogId}/vote": VoteBlogRequest,
    "/g/s/blog/{blogId}/g-vote": VoteBlogRequest,
    "/x{ndcId}/s/blog/{blogId}/vote": VoteBlogRequest,
    "/x{ndcId}/s/item/{blogId}/vote": VoteBlogRequest,
    "/g/s/blog/{blogId}/tipping": TipBlogRequest,
    "/x{ndcId}/s/blog/{blogId}/tipping": TipBlogRequest,
    "/g/s/blog/{blogId}/quiz/result": SubmitQuizResultRequest,
    "/x{ndcId}/s/blog/{blogId}/quiz/result": SubmitQuizResultRequest,
    "/g/s/blog/{blogId}/poll/option/{optionId}/vote": VotePollOptionRequest,
    "/x{ndcId}/s/blog/{blogId}/poll/option/{optionId}/vote": VotePollOptionRequest,
    "/g/s/blog/{blogId}/poll/option": AddPollOptionRequest,
    "/x{ndcId}/s/blog/{blogId}/poll/option": AddPollOptionRequest,
    "/x{ndcId}/s/feed/featured/reorder": ReorderFeaturedBlogsRequest,
    # Bookmarks
    "/g/s/bookmark": AddBookmarkRequest,
    "/x{ndcId}/s/bookmark": AddBookmarkRequest,
    # Catalog
    "/x{ndcId}/s/item-category": CreateCategoryRequest,
    "/x{ndcId}/s/item-category/{categoryId}": EditCategoryRequest,
    "/x{ndcId}/s/item/{itemId}/batch-delete": BatchDeleteItemsRequest,
    "/x{ndcId}/s/item-category/{categoryId}/item-remove": RemoveItemsFromCategoryRequest,
    "/x{ndcId}/s/item/{itemId}/tag": TagItemRequest,
    "/x{ndcId}/s/item/{itemId}/fork": ForkItemRequest,
    "/x{ndcId}/s/item-category/{categoryId}/position": ReorderCategoriesRequest,
    "/x{ndcId}/s/item-category/{categoryId}/item-position": ReorderCategoryItemsRequest,
    "/x{ndcId}/s/item-category/{categoryId}/item-move": MoveCategoryItemsRequest,
    "/x{ndcId}/s/item/reorder": ReorderMyItemsRequest,
    "/x{ndcId}/s/item/{itemId}/contributors": SetItemContributorsRequest,
    "/x{ndcId}/s/knowledge-base-request": SubmitToCatalogRequest,
    "/x{ndcId}/s/knowledge-base-request/{requestId}/approve": ReviewRequestRequest,
    "/x{ndcId}/s/knowledge-base-request/{requestId}/reject": ReviewRequestRequest,
    # Chats
    "/g/s/chat/thread/{chatId}/vvchat-permission": VVChatPermissionRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/vvchat-permission": VVChatPermissionRequest,
    "/g/s/chat/thread/{chatId}": EditChatRequest,
    "/x{ndcId}/s/chat/thread/{chatId}": EditChatRequest,
    "/g/s/chat/thread/{chatId}/member/{uid}/background": EditBackgroundChatRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/member/{uid}/background": EditBackgroundChatRequest,
    "/g/s/chat/thread": CreateChatRequest,
    "/x{ndcId}/s/chat/thread": CreateChatRequest,
    "/g/s/chat/thread/{chatId}/message": SendMessageRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/message": SendMessageRequest,
    "/g/s/chat/thread/{chatId}/co-host": SetCohostsRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/co-host": SetCohostsRequest,
    "/g/s/chat/thread/{chatId}/transfer-organizer": TransferHostRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/transfer-organizer": TransferHostRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/tipping": TipChatRequest,
    "/g/s/chat/thread/{chatId}/tipping": TipChatRequest,
    "/g/s/chat/thread/{chatId}/member/invite": InviteToChatRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/member/invite": InviteToChatRequest,
    "/g/s/chat/thread/{chatId}/member/{userId}": JoinChatRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/member/{userId}": JoinChatRequest,
    "/g/s/chat/thread/{chatId}/mark-as-read": MarkAsReadRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/mark-as-read": MarkAsReadRequest,
    "/g/s/chat/thread/{chatId}/{parameter}/{mode}": ToggleThingsRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/{parameter}/{mode}": ToggleThingsRequest,
    "/g/s/chat/thread/{chatId}/member/{userId}/alert": ChatAlertOptionsRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/member/{userId}/alert": ChatAlertOptionsRequest,
    "/g/s/chat/thread/{chatId}/pin": PinChatRequest,
    "/x{ndcId}/s/chat/thread/{chatId}/pin": PinChatRequest,
    # Comments
    "/g/s/blog/{blogId}/comment": PostCommentRequest,
    "/g/s/blog/{blogId}/comment/{cumId}": PostCommentRequest,
    "/g/s/item/{blogId}/comment": PostCommentRequest,
    "/g/s/item/{blogId}/comment/{cumId}": PostCommentRequest,
    "/x{ndcId}/s/blog/{blogId}/comment": PostCommentRequest,
    "/x{ndcId}/s/blog/{blogId}/comment/{cumId}": PostCommentRequest,
    "/x{ndcId}/s/item/{blogId}/comment": PostCommentRequest,
    "/x{ndcId}/s/item/{blogId}/comment/{cumId}": PostCommentRequest,
    "/g/s/user-profile/{uid}/comment": PostCommentRequest,
    "/g/s/user-profile/{uid}/comment/{cumId}": PostCommentRequest,
    "/x{ndcId}/s/user-profile/{uid}/comment": PostCommentRequest,
    "/x{ndcId}/s/user-profile/{uid}/comment/{cumId}": PostCommentRequest,
    "/g/s/blog/{blogId}/g-comment": PostCommentRequest,
    "/g/s/blog/{blogId}/g-comment/{cumId}": PostCommentRequest,
    "/g/s/item/{blogId}/g-comment": PostCommentRequest,
    "/g/s/item/{blogId}/g-comment/{cumId}": PostCommentRequest,
    "/g/s/user-profile/{uid}/g-comment": PostCommentRequest,
    "/g/s/user-profile/{uid}/g-comment/{cumId}": PostCommentRequest,
    "/g/s/blog/{blogId}/g-comment/{commentId}/g-vote": VoteCommentRequest,
    "/g/s/item/{blogId}/g-comment/{commentId}/g-vote": VoteCommentRequest,
    "/g/s/blog/{blogId}/comment/{commentId}/vote": VoteCommentRequest,
    "/g/s/item/{blogId}/comment/{commentId}/vote": VoteCommentRequest,
    "/x{ndcId}/s/blog/{blogId}/comment/{commentId}/vote": VoteCommentRequest,
    "/x{ndcId}/s/item/{blogId}/comment/{commentId}/vote": VoteCommentRequest,
    "/g/s/user-profile/{uid}/g-comment/{commentId}/g-vote": VoteCommentRequest,
    # Communities
    "/x{ndcId}/s/community/join": JoinCommunityRequest,
    "/x{ndcId}/s/community/leave": LeaveCommunityRequest,
    "/x{ndcId}/s/user-profile/featured/reorder": ReorderFeaturedUsersRequest,
    "/g/s/user-group/{userGroupType}/position": ReorderFeaturedUsersRequest,
    "/x{ndcId}/s/user-group/{userGroupType}/position": ReorderFeaturedUsersRequest,
    "/g/s/user-group/{userGroupType}/{targetId}": InfluencerActionRequest,
    "/x{ndcId}/s/user-group/{userGroupType}/{targetId}": InfluencerActionRequest,
    "/g/s/community/joined/reorder": ReorderCommunitiesRequest,
    "/x{ndcId}/s/community/stats/user-active-time": CountUserActiveTimeRequest,
    "/g/s/sticker-collection/creatable-check": StickerCreatableCheckRequest,
    "/x{ndcId}/s/sticker-collection/creatable-check": StickerCreatableCheckRequest,
    "/g/s/sticker-collection": CreateStickerCollectionRequest,
    "/x{ndcId}/s/sticker-collection": CreateStickerCollectionRequest,
    "/g/s/sticker-collection/{collectionId}": EditStickerCollectionRequest,
    "/x{ndcId}/s/sticker-collection/{collectionId}": EditStickerCollectionRequest,
    "/g/s/sticker-collection/{collectionId}/activate": ActivateStickerCollectionRequest,
    "/x{ndcId}/s/sticker-collection/{collectionId}/activate": ActivateStickerCollectionRequest,
    "/g/s/sticker-collection/{collectionId}/deactivate": DeactivateStickerCollectionRequest,
    "/x{ndcId}/s/sticker-collection/{collectionId}/deactivate": DeactivateStickerCollectionRequest,
    "/x{ndcId}/s/tipping": TippingRequest,
    "/g/s/blog/tipping": TippingRequest,
    # Configurations
    "/g/s/safe-browsing": SafeBrowsingRequest,
    "/x{ndcId}/s/safe-browsing": SafeBrowsingRequest,
    "/g/s/client-config": ClientConfigRequest,
    # Fan Clubs
    "/x{ndcId}/s/influencer/creator-config": CreatorConfigRequest,
    "/x{ndcId}/s/influencer/{creatorUid}": InfluencerActionRequest,
    "/x{ndcId}/s/influencer/{creatorUid}/subscribe": SubscribeInfluencerRequest,
    "/x{ndcId}/s/influencer/{creatorUid}/config": InfluencerConfigRequest,
    # Flag Center
    "/g/s/g-flag": FlagRequest,
    "/x{ndcId}/s/flag": FlagRequest,
    "/x{ndcId}/s/flag/target-object/{objectId}/resolved": ResolveFlagRequest,
    # Links
    "/g/s/link-resolution": LinkResolutionRequest,
    "/g/s-x{ndcId}/link-resolution": LinkResolutionRequest,
    "/x{ndcId}/s/link-resolution": LinkResolutionRequest,
    "/g/s/link-translation": LinkTranslationRequest,
    "/g/s-x{ndcId}/link-translation": LinkTranslationRequest,
    "/x{ndcId}/s/link-translation": LinkTranslationRequest,
    # Logregin
    "/g/s/auth/verify-password": VerifyPasswordRequest,
    "/g/s/auth/change-password": ChangePasswordRequest,
    "/g/s/auth/request-security-validation": RequestSecurityValidationRequest,
    "/g/s/auth/check-security-validation": CheckSecurityValidationRequest,
    "/g/s/auth/otp/confirm": OTPConfirmRequest,
    "/g/s/auth/register": RegisterRequest,
    "/g/s/auth/register-check": RegisterCheckRequest,
    "/g/s/auth/login": LoginRequest,
    "/g/s/auth/logout": LogoutRequest,
    "/g/s/device": DeviceRequest,
    "/x{ndcId}/s/device": DeviceRequest,
    # Moderation Tools
    "/g/s/user-profile/{uid}/ban": BanUserRequest,
    "/x{ndcId}/s/user-profile/{uid}/ban": BanUserRequest,
    "/g/s/user-profile/{uid}/unban": UnbanUserRequest,
    "/x{ndcId}/s/user-profile/{uid}/unban": UnbanUserRequest,
    "/x{ndcId}/s/{object_type}/{object_id}/admin": AdminActionRequest,
    "/x{ndcId}/s/chat/{object_type}/{object_id}/admin": AdminActionRequest,
    "/g/s/{object_type}/{object_id}/admin": AdminActionRequest,
    "/g/s/chat/{object_type}/{object_id}/admin": AdminActionRequest,
    "/x{ndcId}/s/notice": CreateNoticeRequest,
    "/g/s/notice": CreateNoticeRequest,
    # Notification
    "/g/s/notification/checked": NotificationCheckedRequest,
    "/x{ndcId}/s/notification/checked": NotificationCheckedRequest,
    # Personal Stickers
    "/g/s/sticker/save-as": SaveStickerAsRequest,
    "/x{ndcId}/s/sticker/save-as": SaveStickerAsRequest,
    "/g/s/sticker-collection/{collectionId}/stickers": AddStickersToCollectionRequest,
    "/x{ndcId}/s/sticker-collection/{collectionId}/stickers": AddStickersToCollectionRequest,
    "/g/s/sticker-collection/{collectionId}/stickers/batch-delete": BatchDeleteStickersRequest,
    "/x{ndcId}/s/sticker-collection/{collectionId}/stickers/batch-delete": BatchDeleteStickersRequest,
    # Profile
    "/g/s/account/change-amino-id": ChangeAminoIdRequest,
    "/x{ndcId}/s/community/general-check": CommunityGeneralCheckRequest,
    "/g/s/wallet/daily-reward": DailyRewardRequest,
    "/x{ndcId}/s/check-in": CheckInRequest,
    "/g/s/check-in/lottery": CheckInLotteryRequest,
    "/x{ndcId}/s/check-in/lottery": CheckInLotteryRequest,
    "/g/s/check-in/repair": CheckInRepairRequest,
    "/x{ndcId}/s/check-in/repair": CheckInRepairRequest,
    "/g/s/user-profile/{uid}/member": UserProfileMemberRequest,
    "/x{ndcId}/s/user-profile/{uid}/member": UserProfileMemberRequest,
    "/x{ndcId}/s/user-profile/push": UserProfilePushRequest,
    "/g/s/user-profile/push": UserProfilePushRequest,
    "/g/s/user-profile/{uid}": EditUserProfileRequest,
    "/x{ndcId}/s/user-profile/{uid}": EditUserProfileRequest,
    "/g/s/account/{uid}": EditUserProfileRequest,
    "/x{ndcId}/s/account/{uid}": EditUserProfileRequest,
    "/x{ndcId}/s/user-profile/{uid}/online-status": OnlineStatusRequest,
    "/x{ndcId}/s/block/{userId}": BlockUserRequest,
    "/g/s/block/{userId}": BlockUserRequest,
    # Reactions
    "/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/reaction": AddReactionRequest,
    "/x{ndcId}/s/blog/{blogId}/reaction": BlogReactionRequest,
    # Shared Folder
    "/x{ndcId}/s/shared-folder/upload": SharedFolderUploadRequest,
    "/x{ndcId}/s/shared-folder/files": SharedFolderFilesRequest,
    "/x{ndcId}/s/shared-folder/files/batch-delete": BatchDeleteFilesRequest,
    "/x{ndcId}/s/shared-folder/files/{fileId}/title": EditFileTitleRequest,
    "/x{ndcId}/s/shared-folder/folders": CreateFolderRequest,
    "/x{ndcId}/s/shared-folder/folders/reorder": ReorderFoldersRequest,
    "/x{ndcId}/s/shared-folder/folders/{folderId}": EditFolderRequest,
    "/x{ndcId}/s/shared-folder/folders/{folderId}/delete": DeleteFolderRequest,
    "/x{ndcId}/s/shared-folder/folders/{folderId}/files": AddFilesToFolderRequest,
    "/x{ndcId}/s/shared-folder/files/{fileId}/vote": VoteFileRequest,
    "/x{ndcId}/s/shared-folder/files/{fileId}/comment": CommentFileRequest,
    # Store
    "/g/s/avatar-frame/apply": ApplyAvatarFrameRequest,
    "/x{ndcId}/s/avatar-frame/apply": ApplyAvatarFrameRequest,
    "/x{ndcId}/s/store/purchase": StorePurchaseRequest,
    "/g/s/store/purchase": StorePurchaseRequest,
    "/x{ndcId}/s/store/share-requests": ShareRequestsRequest,
    "/g/s/store/share-requests": ShareRequestsRequest,
    # Turtle
    "/turtle/validate": TurtleValidateRequest,
    "/turtle/validate/{why}": TurtleValidateRequest,
    # Upload Media (typically multipart, but included for completeness)
    "/g/s/media/upload": MediaUploadRequest,
    "/x{ndcId}/s/media/upload": MediaUploadRequest,
    "/g/s/media/upload/target/{target}": MediaUploadRequest,
    "/x{ndcId}/s/media/upload/target/{target}": MediaUploadRequest,
}


def get_model_for_route(path: str) -> Optional[type[BaseModel]]:
    """
    Get the Pydantic model for a given route path.

    Args:
        path: The route path pattern (e.g., "/x{ndcId}/s/blog-category")

    Returns:
        The corresponding Pydantic model class, or None if not found.
    """
    return ROUTE_MODELS.get(path)


__all__ = [
    # Common
    "EmptyRequest",
    "NdcIdRequest",
    # AltACM
    "PromoteUserRequest",
    "CreateCommunityRequest",
    "EditCommunityRequest",
    "EditCommunityModulesRequest",
    "EditCommunityNavigationRequest",
    "AddCommunityPageRequest",
    # AltTeam
    "LinkTelegramRequest",
    "UnlinkTelegramRequest",
    "EditAltTeamMemberRequest",
    "ResetPasswordRequest",
    "SetUserStatusRequest",
    "CreateFrameRequest",
    "EditFrameRequest",
    "CreateBubbleRequest",
    "EditBubbleRequest",
    "DisableToggleRequest",
    "DiscoverBannerCreateRequest",
    "DiscoverBannersReorderRequest",
    "DiscoverBannerEditRequest",
    "DiscoverPicksReorderRequest",
    "DiscoverPickSetRequest",
    # Amino+
    "SubscribeRequest",
    "ConfigRequest",
    "PreSubscribeRequest",
    # Blog Categories
    "ReorderBlogCategoriesRequest",
    "BlogCategoryFields",
    "SaveBlogCategoryRequest",
    "SetPostCategoriesRequest",
    # Bookmarks
    "AddBookmarkRequest",
    # Catalog
    "CategoryFields",
    "CreateCategoryRequest",
    "EditCategoryRequest",
    "BatchDeleteItemsRequest",
    "RemoveItemsFromCategoryRequest",
    "TagItemRequest",
    "ForkItemRequest",
    "ReorderCategoriesRequest",
    "ReorderCategoryItemsRequest",
    "MoveCategoryItemsRequest",
    "ReorderMyItemsRequest",
    "SetItemContributorsRequest",
    "SubmitToCatalogRequest",
    "ReviewRequestRequest",
    # Chats
    "VVChatPermissionRequest",
    "ChatApplyBubbleRequest",
    "EditChatRequest",
    "EditBackgroundChatRequest",
    "CreateChatRequest",
    "SendMessageRequest",
    "DeleteMessageRequest",
    "EditMessageRequest",
    "SetCohostsRequest",
    "TransferHostRequest",
    "TipChatRequest",
    "InviteToChatRequest",
    "JoinChatRequest",
    "LeaveChatRequest",
    "MarkAsReadRequest",
    "ToggleThingsRequest",
    "ChatAlertOptionsRequest",
    "PinChatRequest",
    # Comments
    "PostCommentRequest",
    "VoteCommentRequest",
    # Communities
    "JoinCommunityRequest",
    "LeaveCommunityRequest",
    "ReorderFeaturedUsersRequest",
    "ReorderCommunitiesRequest",
    "CountUserActiveTimeRequest",
    "StickerCreatableCheckRequest",
    "CreateStickerCollectionRequest",
    "EditStickerCollectionRequest",
    "ActivateStickerCollectionRequest",
    "DeactivateStickerCollectionRequest",
    "TippingRequest",
    # Configurations
    "SafeBrowsingRequest",
    "ClientConfigRequest",
    # Fan Clubs
    "CreatorConfigRequest",
    "InfluencerActionRequest",
    "SubscribeInfluencerRequest",
    "InfluencerConfigRequest",
    # Flag Center
    "FlagRequest",
    "ResolveFlagRequest",
    # Links
    "LinkResolutionRequest",
    "LinkTranslationRequest",
    # Logregin
    "VerifyPasswordRequest",
    "ChangePasswordRequest",
    "RequestSecurityValidationRequest",
    "CheckSecurityValidationRequest",
    "OTPConfirmRequest",
    "RegisterRequest",
    "RegisterCheckRequest",
    "LoginRequest",
    "LogoutRequest",
    "DeviceRequest",
    # Moderation Tools
    "BanUserRequest",
    "UnbanUserRequest",
    "AdminActionRequest",
    "CreateNoticeRequest",
    # Notification
    "NotificationCheckedRequest",
    # Personal Stickers
    "SaveStickerAsRequest",
    "AddStickersToCollectionRequest",
    "BatchDeleteStickersRequest",
    # Profile
    "ChangeAminoIdRequest",
    "CommunityGeneralCheckRequest",
    "DailyRewardRequest",
    "CheckInRequest",
    "CheckInLotteryRequest",
    "CheckInRepairRequest",
    "UserProfileMemberRequest",
    "UserProfilePushRequest",
    "EditUserProfileRequest",
    "OnlineStatusRequest",
    "BlockUserRequest",
    # Reactions
    "AddReactionRequest",
    "BlogReactionRequest",
    # Shared Folder
    "SharedFolderUploadRequest",
    "SharedFolderFilesRequest",
    "BatchDeleteFilesRequest",
    "EditFileTitleRequest",
    "CreateFolderRequest",
    "ReorderFoldersRequest",
    "EditFolderRequest",
    "DeleteFolderRequest",
    "AddFilesToFolderRequest",
    "VoteFileRequest",
    "CommentFileRequest",
    # Store
    "ApplyAvatarFrameRequest",
    "StorePurchaseRequest",
    "ShareRequestsRequest",
    # Turtle
    "TurtleValidateRequest",
    # Upload Media
    "MediaUploadRequest",
    # Registry
    "ROUTE_MODELS",
    "get_model_for_route",
]
