"""Stable, AltAmino-owned category IDs; unrelated to historical Amino IDs."""

CATEGORY_ROWS = (
    (
        1,
        "Anime & manga",
        "Anime e mangá",
        "Anime y manga",
        "Аниме и манга",
        "الأنمي والمانغا",
        "Anime et manga",
    ),
    (2, "Gaming", "Jogos", "Videojuegos", "Игры", "الألعاب", "Jeux vidéo"),
    (
        3,
        "Art & design",
        "Arte e design",
        "Arte y diseño",
        "Искусство и дизайн",
        "الفن والتصميم",
        "Art et design",
    ),
    (4, "Music", "Música", "Música", "Музыка", "الموسيقى", "Musique"),
    (
        5,
        "Books & writing",
        "Livros e escrita",
        "Libros y escritura",
        "Книги и творчество",
        "الكتب والكتابة",
        "Livres et écriture",
    ),
    (
        6,
        "Movies & series",
        "Filmes e séries",
        "Películas y series",
        "Кино и сериалы",
        "الأفلام والمسلسلات",
        "Films et séries",
    ),
    (
        7,
        "Roleplay",
        "RPG e roleplay",
        "Rol",
        "Ролевые игры",
        "لعب الأدوار",
        "Jeu de rôle",
    ),
    (8, "Furry", "Furry", "Furry", "Фурри", "فوري", "Furry"),
    (
        9,
        "Technology",
        "Tecnologia",
        "Tecnología",
        "Технологии",
        "التكنولوجيا",
        "Technologie",
    ),
    (
        10,
        "Science & education",
        "Ciência e educação",
        "Ciencia y educación",
        "Наука и образование",
        "العلوم والتعليم",
        "Sciences et éducation",
    ),
    (
        11,
        "Lifestyle & hobbies",
        "Estilo de vida e hobbies",
        "Estilo de vida y aficiones",
        "Образ жизни и хобби",
        "نمط الحياة والهوايات",
        "Style de vie et loisirs",
    ),
    (
        12,
        "Sports & fitness",
        "Esportes e fitness",
        "Deportes y fitness",
        "Спорт и фитнес",
        "الرياضة واللياقة",
        "Sports et fitness",
    ),
    (
        13,
        "Fashion & cosplay",
        "Moda e cosplay",
        "Moda y cosplay",
        "Мода и косплей",
        "الأزياء والكوسبلاي",
        "Mode et cosplay",
    ),
    (
        14,
        "Friends & social",
        "Amizades e social",
        "Amistades y social",
        "Друзья и общение",
        "الأصدقاء والتواصل",
        "Amis et vie sociale",
    ),
    (
        15,
        "Animals & nature",
        "Animais e natureza",
        "Animales y naturaleza",
        "Животные и природа",
        "الحيوانات والطبيعة",
        "Animaux et nature",
    ),
    (
        16,
        "Other interests",
        "Outros interesses",
        "Otros intereses",
        "Другие интересы",
        "اهتمامات أخرى",
        "Autres centres d'intérêt",
    ),
)
CATEGORY_IDS = frozenset(r[0] for r in CATEGORY_ROWS)


def category_options(language):
    index = {"en": 1, "pt": 2, "es": 3, "ru": 4, "ar": 5, "fr": 6}.get(
        str(language or "en").split("-")[0].lower(), 1
    )
    return [{"id": r[0], "name": r[index]} for r in CATEGORY_ROWS]


def clean_ids(values):
    if (
        not isinstance(values, list)
        or len(values) > 5
        or any(type(v) is not int or v not in CATEGORY_IDS for v in values)
        or len(set(values)) != len(values)
    ):
        raise ValueError("Invalid main topics")
    return values[:]


def category_labels(values, language):
    ids = set(v for v in (values or []) if type(v) is int)
    return [r["name"] for r in category_options(language) if r["id"] in ids]
