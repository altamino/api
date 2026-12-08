"""Pure, bounded, explainable community discovery signals. No network or user tracking."""

import hashlib
import math
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urlsplit
from helpers.community_ranking_config import CONFIG


def number(value, default=0.0):
    try:
        v = float(value)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError, OverflowError):
        return default


def clamp(value, lo=0.0, hi=1.0):
    return max(lo, min(hi, number(value)))


def normalize(value):
    if not isinstance(value, str):
        return ""
    chars = []
    for c in unicodedata.normalize("NFKC", value).casefold():
        decomposed = unicodedata.normalize("NFD", c)
        if "LATIN" in unicodedata.name(decomposed[0], ""):
            chars.extend(d for d in decomposed if not unicodedata.combining(d))
        else:
            chars.append(c)
    text = "".join(chars)
    return " ".join("".join(c if c.isalnum() else " " for c in text).split())


def tokens(value):
    return list(dict.fromkeys(normalize(value).split()))


def grams(value):
    value = normalize(value).replace(" ", "")
    return sorted({value[i : i + 3] for i in range(max(0, len(value) - 2))})


def url(value):
    if not isinstance(value, str):
        return False
    try:
        p = urlsplit(value)
        return p.scheme in ("https", "http") and bool(p.netloc)
    except ValueError:
        return False


def labels(row):
    from helpers.acm_topics import category_labels

    result = category_labels(row.get("mainTopics"), row.get("lang"))
    for key in ("tags", "userAddedTopicList"):
        values = row.get(key)
        for item in values[:30] if isinstance(values, list) else []:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict):
                for field in ("name", "title", "label", "topicName"):
                    if isinstance(item.get(field), str):
                        result.append(item[field])
                        break
    return list(dict.fromkeys(filter(None, (normalize(v) for v in result))))[:30]


def search_fields(row):
    name = normalize(row.get("name", ""))[:256]
    desc = normalize(row.get("description", ""))[:2000]
    tags = labels(row)
    return dict(
        nameNorm=name,
        aminoNorm=normalize(row.get("aminoId", ""))[:256],
        nameTokens=tokens(name),
        nameTokenGrams=[grams(t) for t in tokens(name)[:12]],
        nameGrams=grams(name)[: CONFIG.max_index_grams],
        descriptionTokens=tokens(desc)[:256],
        tagTokens=list(dict.fromkeys(t for label in tags for t in tokens(label)))[:128],
        topics=tags,
        topic=tags[0] if tags else "",
    )


def completeness(row, defaults=None):
    defaults = defaults or {}
    color = row.get("themeColor")
    custom_color = (
        isinstance(color, str)
        and bool(re.fullmatch(r"#[0-9a-fA-F]{6}", color))
        and color.lower()
        != str(defaults.get("themeColor") or CONFIG.default_color).lower()
    )
    custom_theme = url(row.get("themeUrl")) and row.get("themeUrl") != defaults.get(
        "themeUrl"
    )
    theme = 0.7 * custom_theme + 0.3 * custom_color
    name = normalize(row.get("name", ""))
    nt = name.split()
    # No emoji/style bonus, no language-dependent judgement of originality.
    name_score = min(1, len(name.replace(" ", "")) / 4) if name else 0
    if name and len(set(name.replace(" ", ""))) < 2:
        name_score *= 0.25
    if len(nt) > 12:
        name_score *= 0.6
    icon = url(row.get("icon")) and row.get("icon") != defaults.get("icon")
    media = row.get("mediaList") if isinstance(row.get("mediaList"), list) else []
    banner = url(row.get("coverUrl")) and row.get("coverUrl") != defaults.get(
        "coverUrl"
    )
    banner = banner or any(
        isinstance(m, list) and len(m) > 1 and m[0] == 100 and url(m[1]) for m in media
    )
    text = normalize(row.get("description", ""))
    words = text.split()
    unique = len(set(words))
    description = min(1, unique / 25) * min(1, len(text) / 120)
    if words:
        description *= min(1, unique / max(1, len(words) * 0.45))
    # Organization uses presentation text distinct from the description/media signals.
    tagline = normalize(row.get("tagline", ""))
    guideline = normalize(row.get("guideline", ""))
    organization = 0.5 * (len(tagline) >= 5 and tagline != name) + 0.5 * (
        len(guideline) >= 40 and guideline != text
    )
    parts = dict(
        theme=theme,
        name=name_score,
        icon=float(icon),
        banner=float(banner),
        description=description,
        organization=organization,
    )
    return round(
        100 * sum(CONFIG.completeness_weights[k] * v for k, v in parts.items()), 3
    ), parts


def score(row, metrics, history=None, defaults=None, now=None):
    now = now or datetime.now(timezone.utc)
    h = history or {}
    total = max(0, number(row.get("membersCount")))
    heat = clamp(metrics.get("heat"))
    observed = metrics.get("dailyParticipants")
    daily = [
        max(0, number(x))
        for x in (observed[:14] if isinstance(observed, (list, tuple)) else [])
    ]
    daily += [0] * (14 - len(daily))
    recent = daily[:7]
    prev = daily[7:]
    distinct = max(0, number(metrics.get("participants7")))
    # Continuous shrinkage, never a minimum membership gate.
    confidence = distinct / (distinct + CONFIG.confidence_prior)
    active_days = sum(x > 0 for x in recent) / 7
    last = next((i for i, v in enumerate(daily) if v > 0), 14)
    recency = math.exp(-last / CONFIG.heat_recency_days)
    sustained = 0.55 + 0.45 * active_days
    recent_mean = sum(recent[:3]) / 3
    prior_mean = sum(recent[3:]) / 4
    trend = clamp((recent_mean - prior_mean) / (prior_mean + 3), -1, 1)
    concentration = clamp(metrics.get("topTimeShare"))
    # A single reported-time source has bounded influence, no permanent fraud label.
    trust = 0.65 + 0.35 * confidence
    if concentration > 0.7 and distinct >= 3:
        trust *= 1 - 0.3 * (concentration - 0.7) / 0.3
    vitality = heat * sustained * recency * trust
    authors = max(0, number(metrics.get("postAuthors7")))
    posts = max(0, number(metrics.get("cappedPosts7")))
    # Independent, deduplicated public content, not the activeTime already in heat.
    engagement = (1 - math.exp(-authors / CONFIG.engagement_authors_scale)) * 0.75 + (
        1 - math.exp(-posts / CONFIG.engagement_posts_scale)
    ) * 0.25
    repeat = clamp(
        metrics.get("repeatParticipants14") / max(1, distinct)
        if isinstance(metrics.get("repeatParticipants14"), (int, float))
        else 0
    )
    consistency = 0.65 * active_days + 0.35 * repeat
    size_score = clamp(
        math.log1p(total) / math.log1p(CONFIG.size_normalization_members)
    )
    old_count = number(h.get("membersCount"), -1)
    elapsed = number(h.get("elapsedDays"))
    growth = None
    if old_count >= 0 and elapsed >= CONFIG.growth_min_days:
        # Prior of 50 members bounds small percentage spikes; do not extrapolate missing history.
        growth = clamp(
            (total - old_count)
            / (old_count + CONFIG.growth_prior_members)
            * (7 / max(CONFIG.growth_min_days, elapsed)),
            -1,
            1,
        )
    membership = (
        size_score if growth is None else 0.65 * size_score + 0.35 * clamp(0.5 + growth)
    )
    emerging = (
        clamp(
            0.45 * max(0, trend)
            + 0.3 * (growth if growth is not None and growth > 0 else 0)
            + 0.25 * confidence
        )
        * vitality
    )
    complete, complete_parts = completeness(row, defaults)
    parts = dict(
        heat=vitality,
        engagement=engagement,
        completeness=complete / 100,
        membership=membership,
        consistency=consistency,
        emerging=emerging,
    )
    base = 100 * sum(CONFIG.weights[k] * v for k, v in parts.items())
    # Presentation and historic size cannot buy a high rank without current vitality.
    activity_gate = 0.20 + 0.80 * max(vitality, engagement * 0.8)
    general = base * activity_gate
    phase = (
        int(
            hashlib.sha256(f"{row.get('id')}:{now.date()}".encode()).hexdigest()[:8], 16
        )
        / 0xFFFFFFFF
    )
    exploration = CONFIG.exploration_points * emerging * phase
    trending = (
        0.70 * vitality + 0.15 * engagement + 0.10 * consistency + 0.05 * max(0, trend)
    ) * 100
    popular = (
        (0.50 * size_score + 0.30 * vitality + 0.10 * engagement + 0.10 * consistency)
        * 100
        * (0.25 + 0.75 * max(vitality, engagement))
    )
    emerging_score = (
        (
            0.40 * vitality
            + 0.25 * emerging
            + 0.15 * engagement
            + 0.10 * complete / 100
            + 0.10 * (1 - size_score)
        )
        * 100
        * activity_gate
    )
    return dict(
        general=round(clamp((general + exploration) / 100) * 100, 4),
        trending=round(clamp(trending / 100) * 100, 4),
        popular=round(clamp(popular / 100) * 100, 4),
        emerging=round(clamp(emerging_score / 100) * 100, 4),
        completeness=complete,
        components={k: round(v * 100, 3) for k, v in parts.items()},
        completenessComponents=complete_parts,
        confidence=round(confidence, 4),
        growth=growth,
        trend=round(trend, 4),
        rawHeat=heat,
        activityGate=round(activity_gate, 4),
    )
