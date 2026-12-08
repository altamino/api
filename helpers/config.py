import logging
from os import environ


def _env_bool(name: str, default) -> bool:
    """Parse a boolean env var. "0", "false", "no", "off" are False, not True."""
    value = environ.get(name)
    if value is None:
        return bool(default)
    return value.strip().lower() in ("1", "true", "yes", "on")


class Config:
    """
    Config class that contains all configuration variables from ENV.
    """

    # static values
    LANG_SEGMENTS = ["en", "ru", "es", "ar", "pt", "zh-Hans", "fr"]

    # database connection settings (required)
    REDIS_CONNECTION_STRING = environ.get("REDIS_CONNECTION_STRING")
    MONGODB_CONNECTION_STRING = environ.get("MONGODB_CONNECTION_STRING")
    MONGODB_MAIN_DB = environ.get("MONGODB_MAIN_DB")

    # s3 settings (required)
    S3_SERVICE_NAME = environ.get("S3_SERVICE_NAME")
    S3_ACCESS_KEY = environ.get("S3_ACCESS_KEY")
    S3_SECRET_ACCESS_KEY = environ.get("S3_SECRET_ACCESS_KEY")
    S3_ENDPOINT_URL = environ.get("S3_ENDPOINT_URL")
    S3_BUCKET_NAME = environ.get("S3_BUCKET_NAME")
    MEDIA_BASE_URL = environ.get("MEDIA_BASE_URL")
    # i think it can be static
    # why you need to change them?
    S3_UPLOADS_FOLDER = "user-uploads/"
    S3_IMAGES_FOLDER = S3_UPLOADS_FOLDER + "images/"
    S3_VOICES_FOLDER = S3_UPLOADS_FOLDER + "voices/"
    S3_NDCTHEMES_FOLDER = "ndc-themes/"
    S3_STORE_FOLDER = "store-resources/"

    # maximums settings (optional to configure)
    MAX_FILE_SIZE = int(environ.get("MAX_FILE_SIZE", 5000000))
    # Images get their own (larger) ceiling; base64 length is 4/3 of the bytes.
    MAX_IMAGE_FILE_SIZE = 20 * 1024 * 1024
    MAX_IMAGE_BASE64_SIZE = 4 * ((MAX_IMAGE_FILE_SIZE + 2) // 3)
    MAX_TEXT_SIZE = int(environ.get("MAX_TEXT_SIZE", 2000))
    # hard ceiling for any request body (videos are the largest legit payload)
    MAX_REQUEST_BODY = int(environ.get("MAX_REQUEST_BODY", 32 * 1024 * 1024))
    # max seconds a single activity report may credit (bounded by real elapsed time)
    ACTIVE_REPORT_MAX_INTERVAL = int(environ.get("ACTIVE_REPORT_MAX_INTERVAL", 300))

    # email settings (optional but required if ENABLE_EMAIL is True and if its prod server)
    ENABLE_EMAIL = _env_bool("ENABLE_EMAIL", True)
    # if disabled, any code can be used + no email will be sended
    SMTP_SERVER = environ.get("SMTP_SERVER")
    SMTP_PORT = environ.get("SMTP_PORT")
    SMTP_USER = environ.get("SMTP_USER")
    SMTP_PSWD = environ.get("SMTP_PSWD")
    SMTP_SNDR = environ.get("SMTP_SNDR")
    # [WARNING]
    # might be deprecated soon since mostly we use default ports in the internet
    # for now it's here for backward compatibility and to avoid breaking changes
    SMTP_STARTTLS = environ.get("SMTP_STARTTLS", "true").lower() in ["true", "1"]
    SMTP_SSL = environ.get("SMTP_SSL", "").lower() in ["true", "1"]

    # aquarium encryption keys (required)
    AETHER_KEY = environ.get("AETHER_KEY")  # optional
    FISH_KEY = environ.get("FISH_KEY")  # optional
    FERNET_KEY = environ.get("FERNET_KEY")
    PASSWORD_SALT = environ.get("PASSWORD_SALT")

    # lifetime of the legacy "31" silent-login secret (days)
    SECRET_TTL_DAYS = int(environ.get("SECRET_TTL_DAYS", 90))

    # domains and url (required)
    API_DOMAIN = environ.get("API_DOMAIN")
    API_BASE_URL = environ.get("API_BASE_URL", f"https://{API_DOMAIN}")
    SITE_DOMAIN = environ.get("SITE_DOMAIN")
    SITE_BASE_URL = environ.get("SITE_BASE_URL", f"https://{SITE_DOMAIN}")

    # websocket settings (optional for dev env, required for prod env)
    WS_LINK = environ.get("WS_LINK")
    WS_ADMIN_KEY = environ.get("WS_ADMIN_KEY")
    WS_ADMIN_VERIFY = environ.get("WS_ADMIN_VERIFY")

    # turtlelimit (optional but by default enabled)
    ENABLE_TURTLELIMIT = _env_bool("ENABLE_TURTLELIMIT", True)
    TURNSTILE_TOKEN = environ.get("TURNSTILE_TOKEN")

    # bbnonsfw (optional but by default disabled)
    ENABLE_BBNONSFW = _env_bool("ENABLE_BBNONSFW", False)
    BBNONSFW_API_KEY = environ.get("BBNONSFW_API_KEY")
    BBNONSFW_API_URL = environ.get("BBNONSFW_API_URL")

    # bbnospam (optional but by default disabled)
    # not implemented yet but in future will, so.. just boilerplate code
    ENABLE_BBNOSPAM = _env_bool("ENABLE_BBNOSPAM", False)
    BBNOSPAM_API_KEY = environ.get("BBNOSPAM_API_KEY")
    BBNOSPAM_API_URL = environ.get("BBNOSPAM_API_URL")

    # FCM push notifications (optional but by default disabled)
    ENABLE_PUSH = _env_bool("ENABLE_PUSH", False)
    FCM_SERVICE_ACCOUNT = environ.get("FCM_SERVICE_ACCOUNT")

    AGORA_ADMIN_ONLY_MODE = environ.get("AGORA_ADMIN_ONLY_MODE", "0") == "1"

    @classmethod
    def validate(cls) -> None:
        """Fail fast on a configuration that silently weakens a protection.

        Blake() uses PASSWORD_SALT as the hash key. If it is missing the key is
        None and every password hash becomes unkeyed: anyone holding the database
        could crack passwords without any secret at all.

        Aether() uses AETHER_KEY to build the inspectors used by turtlelimit.
        Without it every worker encrypts with its own random key, so one user's
        rate-limit counter is split between workers and the limit is multiplied
        by the worker count.
        """
        if not cls.PASSWORD_SALT:
            raise RuntimeError(
                "PASSWORD_SALT is not set. Password hashes would be unkeyed; "
                "set PASSWORD_SALT in the environment before starting."
            )
        if len(cls.PASSWORD_SALT) < 16:
            logging.getLogger(__name__).warning(
                "PASSWORD_SALT is shorter than 16 characters; use a long random value."
            )
        if not cls.AETHER_KEY:
            raise RuntimeError(
                "AETHER_KEY is not set. Turtlelimit inspectors would be built with "
                "a random per-process key, splitting rate-limit counters between "
                "workers; set AETHER_KEY (16, 24 or 32 bytes) in the environment "
                "before starting."
            )
