from asyncio import Semaphore, gather, to_thread
from json import load

from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.service_account import Credentials
from httpx import AsyncClient, Limits

from helpers.config import Config
from helpers.database.models import Global, ModelFabric
from helpers.database.mongo import Database
from helpers.processors.cache import CacheProcessor


def load_service_account():
    if not Config.ENABLE_PUSH or not Config.FCM_SERVICE_ACCOUNT:
        return None

    try:
        path = Config.FCM_SERVICE_ACCOUNT.strip()
        with open(path, encoding="utf-8") as file:
            return load(file)
    except Exception as e:
        print("FCM json fail:", e)
        return None


ACCOUNT = load_service_account()
AUTH_SCOPES = ["https://www.googleapis.com/auth/firebase.messaging"]

_http: AsyncClient | None = None


def _http_client() -> AsyncClient:
    """Reuse one FCM connection pool per worker instead of a TLS handshake per batch."""
    global _http
    if _http is None or _http.is_closed:
        _http = AsyncClient(
            timeout=10,
            limits=Limits(max_connections=32, max_keepalive_connections=16),
        )
    return _http


class PushProcessor:
    _limit = Semaphore(16)

    TOKEN_LIFETIME = 60 * 55
    SEND_URL = "https://fcm.googleapis.com/v1/projects/{}/messages:send"
    MAX_DEVICES = 10

    @staticmethod
    async def Register(uid: str | None, data: dict) -> None:
        # require a session: anonymous callers must not plant device tokens
        if not uid:
            return
        token = data.get("deviceToken")
        if not isinstance(token, str) or not token.strip():
            return

        db = await Database().init()
        try:
            devices = db.get(table="Devices")
            existing = await devices.find_one({"deviceToken": token}, {"uid": 1})
            if existing and existing.get("uid") and existing["uid"] != uid:
                # never take over another account's device token
                return
            if not existing and (
                await devices.count_documents({"uid": uid}) >= PushProcessor.MAX_DEVICES
            ):
                return

            document = ModelFabric.Construct(
                Global.Devices,
                deviceToken=token,
                deviceTokenType=data.get("deviceTokenType", 1),
                uid=uid,
                deviceId=data.get("deviceID"),
                locale=data.get("locale"),
                systemPushEnabled=data.get("systemPushEnabled", True),
            )
            await devices.update_one(
                {"deviceToken": document["deviceToken"]},
                {
                    "$set": document,
                    "$setOnInsert": {"createdTime": document.pop("createdTime")},
                },
                upsert=True,
            )
        finally:
            db.close()

    @staticmethod
    async def RemoveDeviceForUser(uid: str | None, device_id: str | None) -> None:
        """Drop the account's device(s) on logout; device_id narrows it to one."""
        if not uid:
            return
        db = await Database().init()
        try:
            query = {"uid": uid}
            if isinstance(device_id, str) and device_id:
                query["deviceId"] = device_id
            await db.get(table="Devices").delete_many(query)
        finally:
            db.close()

    @staticmethod
    async def RemoveAllForUser(uid: str | None) -> None:
        """Drop every device of the account (ban, delete)."""
        if not uid:
            return
        db = await Database().init()
        try:
            await db.get(table="Devices").delete_many({"uid": uid})
        finally:
            db.close()

    @staticmethod
    async def Token() -> str | None:
        cached = await CacheProcessor.Get("accessToken", prefix="fcm:")
        if cached:
            return cached

        try:
            credentials = Credentials.from_service_account_info(
                ACCOUNT, scopes=AUTH_SCOPES
            )
            await to_thread(credentials.refresh, GoogleRequest())
            token = credentials.token
        except Exception as e:
            print("FCM auth fail:", e)
            return None

        if not token:
            print("FCM empty token")
            return None

        await CacheProcessor.Make(
            "accessToken",
            token,
            prefix="fcm:",
            expiring_after=PushProcessor.TOKEN_LIFETIME,
        )

        return token

    @staticmethod
    async def Send(
        client: AsyncClient, accessToken: str, deviceToken: str, message: dict
    ) -> bool:
        try:
            async with PushProcessor._limit:
                response = await client.post(
                    PushProcessor.SEND_URL.format(ACCOUNT["project_id"]),
                    headers={"Authorization": f"Bearer {accessToken}"},
                    json={"message": {"token": deviceToken, **message}},
                )

            if response.status_code == 200:
                return True

            error = response.json().get("error", {})
        except Exception as e:
            print("FCM send fail:", e)
            return False

        if any(
            details.get("errorCode") == "UNREGISTERED"
            for details in error.get("details", [])
        ):
            db = await Database().init()
            await db.get(table="Devices").delete_one({"deviceToken": deviceToken})
            db.close()
        else:
            print("FCM reject msg:", error)

        return False

    @staticmethod
    async def SendToUsers(uids: list, message: dict, ndcId: int = 0) -> int:
        if ACCOUNT is None or not uids:
            return 0

        db = await Database().init()
        try:
            # honour the push master switch globally and per-community
            disabled = {
                r["id"]
                async for r in db.get(table="Users").find(
                    {"id": {"$in": uids}, "pushSettings.pushEnabled": False},
                    {"id": 1},
                )
            }
            if ndcId:
                disabled |= {
                    r["id"]
                    async for r in db.get(f"x{ndcId}", "Users").find(
                        {"id": {"$in": uids}, "pushSettings.pushEnabled": False},
                        {"id": 1},
                    )
                }
            enabled_uids = [u for u in uids if u not in disabled]
            if not enabled_uids:
                return 0
            devices = (
                await db.get(table="Devices")
                .find(
                    {"uid": {"$in": enabled_uids}, "systemPushEnabled": True},
                    {"deviceToken": 1},
                )
                .to_list(length=None)
            )
        finally:
            db.close()

        accessToken = await PushProcessor.Token() if devices else None
        if accessToken is None:
            return 0

        client = _http_client()
        results = await gather(
            *[
                PushProcessor.Send(client, accessToken, device["deviceToken"], message)
                for device in devices
            ],
            return_exceptions=True,
        )

        return sum(result is True for result in results)
