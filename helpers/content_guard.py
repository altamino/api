"""Heuristic checks for unsafe links and zalgo/crash text; a cheap first layer, not a guarantee on its own."""

from __future__ import annotations

import logging
import os
import time
import unicodedata
from collections import Counter

import yaml

log = logging.getLogger(__name__)

# configuration

_BLOCKLIST_PATH = os.environ.get("UNSAFE_LINKS_PATH", "files/unsafe_links.yaml")
# re-stat interval (s); reread only when the blocklist mtime changes
_RELOAD_INTERVAL = 30.0

# unicode general categories
_COMBINING = frozenset({"Mn", "Mc", "Me"})
_INVISIBLE = frozenset({"Cf", "Cc", "Cs", "Co", "Cn"})

# joiners/variation selectors are legit in emoji, so count them separately
_EMOJI_JOINERS = frozenset({"\u200c", "\u200d", "\ufe0e", "\ufe0f"})

# fold lookalike letters so "аmino" with a Cyrillic "а" is caught
_CONFUSABLES = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "е": "e",
        "к": "k",
        "м": "m",
        "н": "h",
        "о": "o",
        "р": "p",
        "с": "c",
        "т": "t",
        "у": "y",
        "х": "x",
        "і": "i",
        "ї": "i",
        "ј": "j",
        "ѕ": "s",
        "ԁ": "d",
        "һ": "h",
        "ӏ": "l",
        "ѵ": "v",
        "ԛ": "q",
        "ԝ": "w",
        "ɡ": "g",
        "α": "a",
        "β": "b",
        "ε": "e",
        "ι": "i",
        "κ": "k",
        "ν": "v",
        "ο": "o",
        "ρ": "p",
        "τ": "t",
        "υ": "u",
        "χ": "x",
        "ω": "w",
    }
)

# fold digit/letter lookalikes in both text and needles
_SKELETON = str.maketrans(
    {
        "4": "a",
        "@": "a",
        "3": "e",
        "1": "i",
        "l": "i",
        "|": "i",
        "!": "i",
        "0": "o",
        "5": "s",
        "$": "s",
        "7": "t",
        "8": "b",
        "6": "g",
    }
)

_DOT_WORDS = (
    "[.]",
    "(.)",
    "{.}",
    "<.>",
    "[dot]",
    "(dot)",
    "{dot}",
    "<dot>",
)

_DOT_MARKERS = (
    ".",
    "\u3002",
    "\uff61",
    "\u2024",
    "\u2025",
    "\u2026",
    "[.]",
    "(.)",
    "{.}",
    "<.>",
    "[dot]",
    "(dot)",
    "{dot}",
    "<dot>",
)

_UNICODE_DOTS = ("\u3002", "\uff61", "\u2024", "\u2025", "\u2026")

_URL_EXTRA = set(".-_/:@?=&#%+~")

# crash-text thresholds (module constants, easy to tune)
CRASH_MAX_STACK = 5
CRASH_MIN_JUNK = 40
CRASH_MAX_REPEAT = 10
CRASH_MIN_DISTINCT_MARKS = 12


# link detection


def _normalize(text: str) -> str:
    """Fold the text into a form where cheap obfuscation disappears."""
    text = unicodedata.normalize("NFKC", text)

    if text.isascii():
        # ASCII has no combining marks: only control characters need removing
        kept = []
        for ch in text:
            if ch.isspace():
                kept.append(" ")
            elif ord(ch) < 32 or ord(ch) == 127:
                continue
            else:
                kept.append(ch)
        text = "".join(kept)
    else:
        kept = []
        for ch in text:
            if ch.isspace():
                kept.append(" ")
                continue
            if unicodedata.category(ch) in _INVISIBLE:
                continue
            kept.append(ch)
        text = "".join(kept)

    text = text.translate(_CONFUSABLES).lower()

    # only run the obfuscation passes whose marker is actually present
    if "[" in text or "(" in text or "{" in text or "<" in text:
        for token in _DOT_WORDS:
            if token in text:
                text = text.replace(token, ".")
    if " dot " in text:
        text = text.replace(" dot ", ".")
    if " точка " in text or " точку " in text:
        text = text.replace(" точка ", ".").replace(" точку ", ".")
    for dot in _UNICODE_DOTS:
        if dot in text:
            text = text.replace(dot, ".")

    return text.replace("\\", "/") if "\\" in text else text


def _compact(text: str) -> str:
    """Keep only alphanumeric characters (drops every separator)."""
    return "".join(ch for ch in text if ch.isalnum())


def _skeleton(text: str) -> str:
    """Map common letter/digit look-alikes to one canonical character."""
    return text.translate(_SKELETON)


def _labelish(value: str) -> bool:
    return 1 <= len(value) <= 63 and all(ch.isalnum() or ch == "-" for ch in value)


def _collapse_spaced(text: str) -> str:
    """Merge letter-spaced fragments like ``e x a m p l e . c o m``; only runs of one-char tokens join."""
    words = text.split()
    if not any(len(word) == 1 for word in words):
        # nothing can be letter-spaced; keep the original formatting
        return text
    out: list[str] = []
    index = 0
    total = len(words)
    while index < total:
        # "example . com" -> "example.com"
        if (
            index + 2 < total
            and words[index + 1] == "."
            and _labelish(words[index])
            and _labelish(words[index + 2])
        ):
            out.append(words[index] + "." + words[index + 2])
            index += 3
            continue

        # "e x a m p l e . c o m" -> "example.com"
        if len(words[index]) == 1 and (words[index].isalnum() or words[index] == "."):
            run = []
            while (
                index < total
                and len(words[index]) == 1
                and (words[index].isalnum() or words[index] == ".")
            ):
                run.append(words[index])
                index += 1
            if (
                index + 1 < total
                and words[index] == "."
                and _labelish(words[index + 1])
            ):
                run.extend((".", words[index + 1]))
                index += 2
            if len(run) >= 3 and any(ch.isalnum() for ch in run):
                out.append("".join(run))
            else:
                out.extend(run)
            continue

        out.append(words[index])
        index += 1

    return " ".join(out)


def _domain_suffix(host: str) -> str:
    host = _normalize(host).strip().strip(".")
    host = host.removeprefix("www.")
    return host


def _looks_like_domain(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    labels = host.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label or len(label) > 63:
            return False
        if label[0] == "-" or label[-1] == "-":
            return False
        if not all(ch.isalnum() or ch == "-" for ch in label):
            return False
    return True


def _idna_variants(host: str) -> set[str]:
    variants = {host}
    try:
        variants.add(host.encode("idna").decode("ascii"))
    except (UnicodeError, ValueError):
        pass
    for label in host.split("."):
        if label.startswith("xn--"):
            try:
                variants.add(host.replace(label, label.encode("ascii").decode("idna")))
            except (UnicodeError, ValueError):
                pass
    return {_domain_suffix(value) for value in variants if value}


def _hosts_from_run(run: str):
    run = run.strip(".-_/:@?=&#%+~")
    if not run:
        return

    candidates = [run]
    # user@host: check both sides (displayed user differs from host)
    if "@" in run:
        before, _, after = run.rpartition("@")
        candidates.append(after)
        candidates.append(before)

    # host:port or label:domain. Check both sides when there is no scheme
    if ":" in run and "://" not in run:
        before, _, after = run.rpartition(":")
        candidates.append(before)
        candidates.append(after)

    for candidate in candidates:
        value = candidate
        if "://" in value:
            value = value.split("://", 1)[1]
        for separator in ("/", "?", "#"):
            value = value.split(separator, 1)[0]
        if ":" in value:
            value = value.split(":", 1)[0]
        value = value.strip(".-_")
        if _looks_like_domain(value):
            yield value


def _iter_hosts(text: str):
    run: list[str] = []
    for ch in text:
        if ch.isalnum() or ch in _URL_EXTRA:
            run.append(ch)
        elif run:
            yield from _hosts_from_run("".join(run))
            run = []
    if run:
        yield from _hosts_from_run("".join(run))


class _Blocklist:
    __slots__ = ("compact_set", "domain_set", "domains", "skeleton_set")

    def __init__(self):
        self.domains: tuple[str, ...] = ()
        self.domain_set: frozenset[str] = frozenset()
        self.compact_set: frozenset[str] = frozenset()
        self.skeleton_set: frozenset[str] = frozenset()

    @property
    def active(self) -> bool:
        return bool(self.domains)


_EMPTY_BLOCKLIST = _Blocklist()
_BLOCKLIST = _EMPTY_BLOCKLIST
_BLOCKLIST_MTIME: float | None = None
_LAST_STAT = 0.0


def reload_unsafe_links(path: str | None = None) -> None:
    """(Re)load the blocklist. Safe to call from a startup hook or admin tool."""
    global _BLOCKLIST, _BLOCKLIST_MTIME, _LAST_STAT

    source = path or _BLOCKLIST_PATH
    try:
        with open(source, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
    except FileNotFoundError:
        log.warning(
            "content_guard: %s not found; unsafe-link filter is inactive", source
        )
        _BLOCKLIST = _EMPTY_BLOCKLIST
        _BLOCKLIST_MTIME = None
        _LAST_STAT = time.monotonic()
        return
    except Exception as exc:  # noqa: BLE001 - a bad list must not break requests
        log.error(
            "content_guard: cannot read %s (%s); keeping previous list", source, exc
        )
        _LAST_STAT = time.monotonic()
        return

    domains: list[str] = []

    if isinstance(raw, dict):
        for item in raw.get("domains") or ():
            value = _domain_suffix(str(item))
            if value:
                domains.append(value)
    elif isinstance(raw, list):
        # bare list is treated as domains
        for item in raw:
            value = _domain_suffix(str(item))
            if value:
                domains.append(value)

    domains = sorted(set(domains))

    blocklist = _Blocklist()
    blocklist.domains = tuple(domains)
    blocklist.domain_set = frozenset(domains)
    compact_set = set()
    skeleton_set = set()
    for domain in domains:
        compact = _compact(domain)
        if len(compact) >= 6:
            compact_set.add(compact)
            skeleton_set.add(_skeleton(compact))
    blocklist.compact_set = frozenset(compact_set)
    blocklist.skeleton_set = frozenset(skeleton_set)

    _BLOCKLIST = blocklist
    try:
        _BLOCKLIST_MTIME = os.stat(source).st_mtime
    except OSError:
        _BLOCKLIST_MTIME = None
    _LAST_STAT = time.monotonic()
    log.info("content_guard: loaded %d domains from %s", len(domains), source)


def _current_blocklist() -> _Blocklist:
    global _LAST_STAT

    now = time.monotonic()
    if now - _LAST_STAT < _RELOAD_INTERVAL:
        return _BLOCKLIST
    _LAST_STAT = now
    try:
        mtime = os.stat(_BLOCKLIST_PATH).st_mtime
    except OSError:
        return _BLOCKLIST
    if mtime != _BLOCKLIST_MTIME:
        reload_unsafe_links()
    return _BLOCKLIST


def _blocked_domain(host: str, blocklist: _Blocklist) -> str | None:
    candidate = _domain_suffix(host)
    if not candidate:
        return None
    for variant in _idna_variants(candidate):
        labels = variant.split(".")
        for index in range(len(labels)):
            suffix = ".".join(labels[index:])
            if suffix in blocklist.domain_set:
                return suffix
            packed = _compact(suffix)
            if len(packed) < 6:
                continue
            if packed in blocklist.compact_set:
                return suffix
            if _skeleton(packed) in blocklist.skeleton_set:
                return suffix
    return None


def find_unsafe_link(text: str) -> str | None:
    """Return the matched blocklist entry, or ``None`` when the text is clean."""
    if not isinstance(text, str) or not text:
        return None

    blocklist = _current_blocklist()
    if not blocklist.active:
        return None

    # no dot means no domain; extra markers catch dot obfuscation
    lowered = text.lower()
    if (
        not any(marker in lowered for marker in _DOT_MARKERS)
        and " dot " not in lowered
        and "точка" not in lowered
    ):
        return None

    normalised = _normalize(text)
    collapsed = _collapse_spaced(normalised)

    # strip scheme/path/port; _blocked_domain handles subdomains and leet
    if "." in collapsed:
        for host in _iter_hosts(collapsed):
            matched = _blocked_domain(host, blocklist)
            if matched is not None:
                return matched

    return None

    return None


# zalgo / crash text detection


def looks_like_crash_text(text: str) -> bool:
    """Heuristically detect text that is meant to break rendering."""
    if not isinstance(text, str) or not text:
        return False

    # NFC composes accents; zalgo marks stay countable
    text = unicodedata.normalize("NFC", text)

    if text.isascii():
        # ascii has no marks; only a long control-char run counts
        controls = sum(1 for ch in text if ord(ch) < 32 and not ch.isspace())
        return controls >= CRASH_MAX_REPEAT

    base = 0
    marks = 0
    invisible = 0
    joiners = 0
    max_stack = 0
    stack = 0
    frequency: Counter[str] = Counter()

    for ch in text:
        if ch.isspace():
            stack = 0
            continue

        category = unicodedata.category(ch)

        if category in _COMBINING:
            marks += 1
            stack += 1
            max_stack = max(max_stack, stack)
            frequency[ch] += 1
        elif category in _INVISIBLE:
            if ch in _EMOJI_JOINERS:
                joiners += 1
            else:
                invisible += 1
                frequency[ch] += 1
            if ch not in _EMOJI_JOINERS:
                stack = 0
        else:
            base += 1
            stack = 0

    junk = marks + invisible
    if junk == 0 and joiners == 0:
        return False

    # a single base character carrying a tower of diacritics
    if max_stack >= CRASH_MAX_STACK:
        return True

    # same invisible mark repeated, even with spaces
    if frequency and max(frequency.values()) >= CRASH_MAX_REPEAT:
        return True

    # mostly combining/format characters
    if junk >= CRASH_MIN_JUNK and junk >= 3 * max(base, 1):
        return True

    # no visible characters at all
    if base == 0:
        return True

    # a wide assortment of marks stacked together is the classic zalgo look
    distinct_marks = sum(
        1 for ch in frequency if unicodedata.category(ch) in _COMBINING
    )
    if (
        distinct_marks >= CRASH_MIN_DISTINCT_MARKS
        and marks >= 2 * CRASH_MIN_DISTINCT_MARKS
    ):
        return True

    # extreme average stacking even if it never forms one huge run
    if marks >= CRASH_MIN_JUNK and marks >= 4 * base:
        return True

    # invisible joiner spam; emoji sequences keep visible symbols
    return bool(joiners >= 64 and joiners >= 2 * base)


# public helpers

LINK = "link"
CRASH = "crash"


def check_text(text: str) -> str | None:
    """Return ``LINK``, ``CRASH`` or ``None`` for a single value."""
    if not isinstance(text, str) or not text:
        return None
    if find_unsafe_link(text) is not None:
        return LINK
    if looks_like_crash_text(text):
        return CRASH
    return None


def first_reason(*texts: str) -> str | None:
    """Check several values in order and return the first problem found."""
    for value in texts:
        reason = check_text(value)
        if reason is not None:
            return reason
    return None


def guard_answer(reason: str, spent_time: float = 0, lang: str = "en"):
    """Build the API error response for a reason returned by :func:`check_text`."""
    from objects import Errors

    if reason == LINK:
        return Errors.UnsafeLink(spent_time, lang)
    if reason == CRASH:
        return Errors.CrashText(spent_time, lang)
    return None


reload_unsafe_links()
