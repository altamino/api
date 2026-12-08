"""Bounded public RSS/Atom fetcher: DNS pinning, redirects revalidated, no proxy."""

import asyncio, ipaddress, socket, ssl, http.client, re
from time import monotonic
from urllib.parse import urlsplit, urlunsplit, urljoin
from xml.etree import ElementTree as ET
from html.parser import HTMLParser
from datetime import datetime, UTC
from email.utils import parsedate_to_datetime

MAX_BYTES = 1024 * 1024
TIMEOUT = 12
GATE = asyncio.Semaphore(3)
UA = "AltAmino-CommunityFeeds/1.0 (+https://altamino.top)"


class FeedError(ValueError):
    pass


def url_parts(url):
    if (
        not isinstance(url, str)
        or len(url) > 2048
        or any(ord(c) < 33 or ord(c) == 127 for c in url)
    ):
        raise FeedError("invalid URL")
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        raise FeedError("invalid URL")
    if (
        u.scheme not in ("https", "http")
        or not u.hostname
        or u.username
        or u.password
        or u.fragment
    ):
        raise FeedError("invalid URL")
    host = u.hostname.rstrip(".").lower()
    if (
        not re.fullmatch(r"[a-z0-9.-]+", host)
        or "." not in host
        or host == "localhost"
        or host.endswith(
            (
                ".local",
                ".internal",
                ".localhost",
                ".onion",
                ".home",
                ".test",
                ".invalid",
            )
        )
        or host == "altamino.top"
        or host.endswith(".altamino.top")
    ):
        raise FeedError("invalid host")
    if port not in (None, 443 if u.scheme == "https" else 80):
        raise FeedError("invalid port")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not public_ip(host):
        raise FeedError("non-public destination")
    return u, host, port or (443 if u.scheme == "https" else 80)


def public_ip(address):
    ip = ipaddress.ip_address(address)
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_link_local
        or ip.is_loopback
        or ip.is_private
    )


async def resolve(host, port):
    try:
        rows = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
            4,
        )
    except (OSError, asyncio.TimeoutError):
        raise FeedError("DNS lookup failed")
    addresses = list(dict.fromkeys(row[4][0] for row in rows))
    if not addresses or any(not public_ip(a) for a in addresses):
        raise FeedError("non-public destination")
    return addresses[:6]


def request_pinned(u, host, port, addresses, deadline):
    # Use the exact validated IP for the TCP connection and the original host
    # for Host, TLS SNI, and certificate validation. No environment proxies.
    path = urlunsplit(("", "", u.path or "/", u.query, ""))
    last = None
    for ip in addresses:
        if monotonic() >= deadline:
            break
        conn = None
        try:
            remain = max(0.1, deadline - monotonic())
            conn = http.client.HTTPConnection(host, port, timeout=min(4, remain))
            sock = socket.create_connection((ip, port), timeout=min(4, remain))
            try:
                if u.scheme == "https":
                    sock = ssl.create_default_context().wrap_socket(
                        sock, server_hostname=host
                    )
            except BaseException:
                sock.close()
                raise
            conn.sock = sock
            sock.settimeout(max(0.1, min(4, deadline - monotonic())))
            conn.request(
                "GET",
                path,
                headers={
                    "Host": host,
                    "User-Agent": UA,
                    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.5, */*;q=0.1",
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                },
            )
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                return resp.status, resp.getheader("Location"), b""
            if resp.status != 200:
                raise FeedError("source returned HTTP " + str(resp.status))
            if resp.getheader("Content-Encoding", "identity").lower() not in (
                "",
                "identity",
            ):
                raise FeedError("unsupported content encoding")
            length = resp.getheader("Content-Length")
            if length and (not length.isdigit() or int(length) > MAX_BYTES):
                raise FeedError("feed too large")
            chunks = []
            total = 0
            while True:
                if monotonic() >= deadline:
                    raise FeedError("feed timed out")
                sock.settimeout(max(0.1, min(4, deadline - monotonic())))
                chunk = resp.read1(min(65536, MAX_BYTES - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    raise FeedError("feed too large")
                chunks.append(chunk)
            return 200, None, b"".join(chunks)
        except FeedError:
            raise
        except (OSError, http.client.HTTPException, ssl.SSLError) as e:
            last = e
        finally:
            if conn:
                conn.close()
    raise FeedError("connection failed")


async def fetch(url):
    async with GATE:
        deadline = monotonic() + TIMEOUT
        for _ in range(4):
            u, host, port = url_parts(url)
            addresses = await resolve(host, port)
            if monotonic() >= deadline:
                raise FeedError("feed timed out")
            try:
                status, location, raw = await asyncio.wait_for(
                    asyncio.to_thread(
                        request_pinned, u, host, port, addresses, deadline
                    ),
                    max(0.1, deadline - monotonic()),
                )
            except asyncio.TimeoutError:
                raise FeedError("feed timed out")
            if status == 200:
                return raw, url
            if not location:
                raise FeedError("invalid redirect")
            nxt = urljoin(url, location)
            if u.scheme == "https" and urlsplit(nxt).scheme != "https":
                raise FeedError("unsafe redirect")
            url = nxt
        raise FeedError("too many redirects")


class Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if tag in ("p", "br", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
        if tag in ("p", "div", "li"):
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def clean(value, limit):
    p = Text()
    try:
        p.feed(str(value or "")[:20000])
        v = "".join(p.parts)
    except Exception:
        v = str(value or "")[:20000]
    return " ".join(v.split())[:limit]


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def nodes(parent, name):
    return [c for c in parent if local(c.tag) == name]


def first(parent, *names):
    for name in names:
        for c in nodes(parent, name):
            value = "".join(c.itertext()).strip()
            if value:
                return value
    return ""


def safe_link(value, base):
    if not value:
        return None
    try:
        u = urljoin(base, value)
        url_parts(u)
        return u
    except (ValueError, FeedError):
        return None


def item_link(node, base):
    for c in nodes(node, "link"):
        if c.attrib.get("rel", "alternate") in ("", "alternate"):
            v = safe_link(c.attrib.get("href") or c.text, base)
            if v:
                return v
    return None


def date(value):
    if value:
        try:
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return min(dt.astimezone(UTC), datetime.now(UTC)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def parse_feed(raw, base):
    if len(raw) > MAX_BYTES:
        raise FeedError("feed too large")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise FeedError("unsupported XML encoding")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", text, re.I):
        raise FeedError("unsafe XML")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise FeedError("not an RSS/Atom feed")
    kind = local(root.tag)
    if kind == "rss":
        channels = nodes(root, "channel")
        if not channels:
            raise FeedError("missing channel")
        channel = channels[0]
        entries = nodes(channel, "item")
    elif kind == "feed":
        channel = root
        entries = nodes(root, "entry")
    elif kind == "rdf":
        channels = nodes(root, "channel")
        if not channels:
            raise FeedError("missing channel")
        channel = channels[0]
        entries = nodes(root, "item")
    else:
        raise FeedError("not an RSS/Atom feed")
    title = clean(first(channel, "title"), 160) or urlsplit(base).hostname
    items = []
    seen = set()
    for node in entries[:50]:
        link = item_link(node, base)
        if not link or link in seen:
            continue
        seen.add(link)
        name = clean(first(node, "title"), 200)
        if not name:
            continue
        summary = clean(first(node, "summary", "description"), 500)
        items.append(
            {
                "link": link,
                "title": name,
                "summary": summary,
                "publishedTime": date(
                    first(node, "published", "pubdate", "updated", "date")
                ),
            }
        )
    return {
        "title": title,
        "items": items,
        "language": clean(first(channel, "language"), 12) or None,
    }


def normalize(kind, url):
    if type(kind) is not int or kind not in (1, 2, 100) or not isinstance(url, str):
        raise FeedError("invalid source")
    url = url.strip()
    if kind == 2:
        if re.fullmatch(r"(?:r/)?[A-Za-z0-9_]{2,21}", url):
            sub = url.split("/")[-1]
        else:
            u, h, _ = url_parts(url)
            if h not in ("reddit.com", "www.reddit.com", "old.reddit.com"):
                raise FeedError("invalid Reddit URL")
            m = re.fullmatch(r"/r/([A-Za-z0-9_]{2,21})(?:/\.rss|/)?", u.path)
            if not m:
                raise FeedError("provide a subreddit")
            sub = m[1]
        return "https://www.reddit.com/r/" + sub.lower() + "/.rss"
    if kind == 1:
        if re.fullmatch(r"@[A-Za-z0-9_.-]{3,100}", url):
            url = "https://www.youtube.com/" + url
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", url):
            return "https://www.youtube.com/feeds/videos.xml?channel_id=" + url
        u, h, _ = url_parts(url)
        if h not in ("youtube.com", "www.youtube.com", "m.youtube.com"):
            raise FeedError("invalid YouTube URL")
        m = re.fullmatch(r"/channel/(UC[A-Za-z0-9_-]{22})/?", u.path)
        if m:
            return "https://www.youtube.com/feeds/videos.xml?channel_id=" + m[1]
        if u.path == "/feeds/videos.xml" and re.fullmatch(
            r"channel_id=UC[A-Za-z0-9_-]{22}", u.query
        ):
            return "https://www.youtube.com/feeds/videos.xml?" + u.query
        if re.fullmatch(r"/@[A-Za-z0-9_.-]{3,100}/?", u.path):
            return "https://www.youtube.com" + u.path.rstrip("/")
        raise FeedError("provide a YouTube channel URL or ID")
    u, h, p = url_parts(url)
    return urlunsplit((u.scheme, h, u.path or "/", u.query, ""))


async def load(kind, url):
    normalized = normalize(kind, url)
    if kind == 1 and "/@" in normalized:
        raw, _ = await fetch(normalized)
        page = raw.decode("utf-8", errors="replace")
        # Public channel metadata only; no authentication, scraping cookies or API keys.
        m = re.search(
            r'<meta\s+itemprop=["\']channelId["\']\s+content=["\'](UC[A-Za-z0-9_-]{22})["\']',
            page,
            re.I,
        )
        if not m:
            m = re.search(r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"', page)
        if not m:
            raise FeedError("channel ID unavailable; use a /channel/ URL")
        normalized = normalize(1, m[1])
    raw, final = await fetch(normalized)
    return normalized, parse_feed(raw, final)
