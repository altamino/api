from re import escape, match
from smtplib import SMTP

from httpx import AsyncClient
from redmail import EmailSender

from helpers.config import Config


class EmailProcessor:
    """Validate e-mails and reject disposable addresses."""

    CANT_SEND_HERE = [
        # "icloud.com"
    ]

    PERMATRUSTED = [
        "gmail.com",
        "icloud.com",
        "hotmail.com",
        "outlook.com",
    ]

    # Gmail ignores dots in the local part and treats these as one mailbox.
    GMAIL_DOMAINS = ("gmail.com", "googlemail.com")

    @staticmethod
    def Normalize(email) -> str:
        """Trim and lowercase; this is the form stored and compared."""
        return str(email or "").strip().lower()

    @staticmethod
    def Canonical(email) -> str:
        """Mailbox identity used to detect duplicate accounts.

        Gmail delivers ``a.b@gmail.com``, ``ab@googlemail.com`` and
        ``ab+tag@gmail.com`` to the same inbox, so all of them are one account.
        Canonicalising here stops dot/plus variants from registering again.
        """
        value = EmailProcessor.Normalize(email)
        local, at, domain = value.partition("@")
        if at and domain in EmailProcessor.GMAIL_DOMAINS:
            local = local.split("+", 1)[0].replace(".", "")
            domain = "gmail.com"
        return f"{local}@{domain}" if at else value

    @staticmethod
    def CanonicalRegex(email) -> str:
        """Regex matching any stored spelling of this mailbox.

        Used to find legacy rows that predate ``emailKey``. Non-Gmail addresses
        only differ by case and surrounding space, which the caller handles.
        """
        value = EmailProcessor.Normalize(email)
        local, at, domain = value.partition("@")
        if not at or domain not in EmailProcessor.GMAIL_DOMAINS:
            return "^" + escape(value) + "$"
        base = local.split("+", 1)[0].replace(".", "")
        if not base:
            return "^" + escape(value) + "$"
        body = "[.]*".join(escape(char) for char in base)
        return "^" + body + "([+][^@]*)?@(?:gmail|googlemail)[.]com$"

    @staticmethod
    async def Validate(email: str) -> bool:
        """True if the e-mail is valid and not disposable."""

        if not isinstance(email, str):
            return False

        email = email.strip()
        if not match(
            r"^([a-z0-9]+(?:[._-][a-z0-9]+)*)@([a-z0-9]+(?:[.-][a-z0-9]+)*\.[a-z]{2,})$",
            email.lower(),
        ):
            return False

        # domain can't receive mail here
        if email.partition("@")[2] in EmailProcessor.CANT_SEND_HERE:
            return False

        # trusted providers need no disposable check (#12)
        if email.partition("@")[2] in EmailProcessor.PERMATRUSTED:
            return True

        try:
            # 10s timeout avoids blocking (#12)
            async with AsyncClient(timeout=10) as client:
                request = await client.get(
                    "https://disposable.debounce.io", params={"email": email}
                )
                info = request.json()
        except Exception:
            # fail closed when the disposable-mail service is unreachable
            return False

        judge_said = str(info.get("disposable", "false")).lower()
        return judge_said == "false"

    @staticmethod
    def SendEmail(
        receiver: str,
        subject: str,
        html: str,
        text: str | None = None,
        body_images: dict | None = None,
    ) -> bool:
        try:
            email = EmailSender(
                host=Config.SMTP_SERVER,
                port=Config.SMTP_PORT,
                username=Config.SMTP_USER,
                password=Config.SMTP_PSWD,
                use_starttls=Config.SMTP_STARTTLS,
                cls_smtp=SMTP,
            )
            email.domain_name = Config.SITE_DOMAIN
            email.send(
                sender=Config.SMTP_SNDR,
                subject=subject,
                receivers=[receiver],
                html=html,
                text=text,
                body_images=body_images,
            )
            return True
        except Exception as e:
            print(e)
            return False
