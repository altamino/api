"""Amino+ switches: each A+ feature can be locked to Amino+ or opened to everyone by the team (AltTeam / admin
route), at once, without an app update. Stored in global PlusFeatures {key, plusOnly}; read through a short cache
shared by sync and async callers (reloaded in the background every few seconds, at most)."""

import asyncio
import time

FEATURES = {
    # key: default (True = Amino+ only), labels in every AltTeam language
    "card_color": (
        True,
        {
            "pt": "Cor livre e degradê do mini perfil",
            "en": "Mini profile free color and gradient",
            "es": "Color libre y degradado del mini perfil",
            "ru": "Свободный цвет и градиент мини-профиля",
            "uk": "Вільний колір і градієнт міні-профілю",
            "de": "Freie Farbe und Verlauf des Mini-Profils",
            "fr": "Couleur libre et dégradé du mini profil",
            "ar": "لون حر وتدرج للملف المصغر",
            "hi": "मिनी प्रोफ़ाइल का मुक्त रंग और ग्रेडिएंट",
            "ja": "ミニプロフィールの自由な色とグラデーション",
            "ko": "미니 프로필 자유 색상과 그라데이션",
            "zh": "迷你资料卡自由颜色与渐变",
        },
    ),
    "banner": (
        False,
        {
            "pt": "Banner do mini perfil",
            "en": "Mini profile banner",
            "es": "Banner del mini perfil",
            "ru": "Баннер мини-профиля",
            "uk": "Банер міні-профілю",
            "de": "Banner des Mini-Profils",
            "fr": "Bannière du mini profil",
            "ar": "لافتة الملف المصغر",
            "hi": "मिनी प्रोफ़ाइल बैनर",
            "ja": "ミニプロフィールのバナー",
            "ko": "미니 프로필 배너",
            "zh": "迷你资料卡横幅",
        },
    ),
    "banner_animated": (
        True,
        {
            "pt": "Banner animado (GIF)",
            "en": "Animated banner (GIF)",
            "es": "Banner animado (GIF)",
            "ru": "Анимированный баннер (GIF)",
            "uk": "Анімований банер (GIF)",
            "de": "Animiertes Banner (GIF)",
            "fr": "Bannière animée (GIF)",
            "ar": "لافتة متحركة (GIF)",
            "hi": "एनिमेटेड बैनर (GIF)",
            "ja": "アニメーションバナー（GIF）",
            "ko": "움직이는 배너 (GIF)",
            "zh": "动态横幅（GIF）",
        },
    ),
    "profile_music": (
        False,
        {
            "pt": "Música do perfil",
            "en": "Profile music",
            "es": "Música del perfil",
            "ru": "Музыка профиля",
            "uk": "Музика профілю",
            "de": "Profilmusik",
            "fr": "Musique du profil",
            "ar": "موسيقى الملف الشخصي",
            "hi": "प्रोफ़ाइल संगीत",
            "ja": "プロフィール音楽",
            "ko": "프로필 음악",
            "zh": "个人资料音乐",
        },
    ),
    "name_style": (
        True,
        {
            "pt": "Cor personalizada do nome",
            "en": "Custom name color",
            "es": "Color personalizado del nombre",
            "ru": "Свой цвет имени",
            "uk": "Власний колір імені",
            "de": "Eigene Namensfarbe",
            "fr": "Couleur de pseudo personnalisée",
            "ar": "لون اسم مخصص",
            "hi": "नाम का कस्टम रंग",
            "ja": "名前のカスタムカラー",
            "ko": "이름 맞춤 색상",
            "zh": "自定义名字颜色",
        },
    ),
    "profile_badge": (
        True,
        {
            "pt": "Emblema personalizado (emoji/figurinha)",
            "en": "Custom profile badge (emoji/sticker)",
            "es": "Insignia personalizada (emoji/sticker)",
            "ru": "Свой значок профиля (эмодзи/стикер)",
            "uk": "Власний значок профілю (емодзі/стікер)",
            "de": "Eigenes Profilabzeichen (Emoji/Sticker)",
            "fr": "Badge de profil personnalisé (emoji/sticker)",
            "ar": "شارة ملف مخصصة (إيموجي/ملصق)",
            "hi": "कस्टम प्रोफ़ाइल बैज (इमोजी/स्टिकर)",
            "ja": "カスタムプロフィールバッジ（絵文字/スタンプ）",
            "ko": "맞춤 프로필 배지 (이모지/스티커)",
            "zh": "自定义资料徽章（表情/贴纸）",
        },
    ),
    "personal_stickers": (
        True,
        {
            "pt": "Figurinhas pessoais",
            "en": "Personal stickers",
            "es": "Stickers personales",
            "ru": "Личные стикеры",
            "uk": "Особисті стікери",
            "de": "Persönliche Sticker",
            "fr": "Stickers personnels",
            "ar": "ملصقات شخصية",
            "hi": "निजी स्टिकर",
            "ja": "パーソナルスタンプ",
            "ko": "개인 스티커",
            "zh": "个人贴纸",
        },
    ),
    "streak_repair": (
        True,
        {
            "pt": "Recuperar sequência de check-in grátis",
            "en": "Free check-in streak repair",
            "es": "Recuperar racha de check-in gratis",
            "ru": "Бесплатное восстановление серии отметок",
            "uk": "Безкоштовне відновлення серії відміток",
            "de": "Kostenlose Check-in-Serie wiederherstellen",
            "fr": "Réparation gratuite de la série de check-in",
            "ar": "استعادة سلسلة تسجيل الحضور مجانًا",
            "hi": "चेक-इन स्ट्रीक मुफ़्त में ठीक करें",
            "ja": "チェックイン連続記録の無料修復",
            "ko": "출석 연속 기록 무료 복구",
            "zh": "免费修复签到连续记录",
        },
    ),
}
TABLE = "PlusFeatures"
TTL = 15

_cache: dict = {}
_loaded = 0.0
_task = None


def default(key):
    return FEATURES[key][0]


def plus_only(key: str) -> bool:
    """True when the feature is locked to Amino+ (cached; refreshes itself in the background)."""
    _kick()
    value = _cache.get(key)
    return default(key) if value is None else value


async def plus_only_now(key: str) -> bool:
    """Same, but waits for the first load (use in request handlers)."""
    if not _loaded:
        await reload()
    return plus_only(key)


def _kick():
    global _task
    if time.time() - _loaded < TTL or (_task and not _task.done()):
        return
    try:
        _task = asyncio.get_running_loop().create_task(reload())
    except RuntimeError:
        pass


async def reload():
    global _cache, _loaded
    from helpers.database.mongo import Database

    db = await Database().init()
    try:
        rows = {
            r["key"]: bool(r.get("plusOnly"))
            async for r in db.get(table=TABLE).find({}, {"key": 1, "plusOnly": 1})
        }
        _cache = {k: rows.get(k) for k in FEATURES}
        _loaded = time.time()
    except Exception as e:
        print("plus_switch reload:", e)
    finally:
        db.close()


async def listing(lang="en"):
    await reload()
    lang = (lang or "en")[:2]
    return [
        {
            "key": k,
            "name": labels.get(lang) or labels["en"],
            "plusOnly": plus_only(k),
            "default": d,
        }
        for k, (d, labels) in FEATURES.items()
    ]


async def allowed(user, key: str) -> bool:
    """The user may use the feature now (free, or has Amino+)."""
    if not await plus_only_now(key):
        return True
    from helpers.profile_badges import plus_active

    return plus_active(user or {})


PLUS_FIELDS = {"isPaidSubscriber": 1, "aminoPlus": 1, "adminPlus": 1}

_REQUIRED = {
    "pt": "Recurso exclusivo do Amino+",
    "es": "Función exclusiva de Amino+",
    "ru": "Доступно только с Amino+",
    "fr": "Fonctionnalité réservée aux membres Amino+",
    "en": "This feature is for Amino+ members",
}


def required_answer(spent_time=0, lang="en"):
    """The app shows api:message of a 110 refusal as is."""
    from objects import Base

    return Base.Answer(
        api_status_code=110,
        html_status_code=400,
        api_message=_REQUIRED.get((lang or "en")[:2], _REQUIRED["en"]),
        spent_time=spent_time,
    )
