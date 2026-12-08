"""Parameters for discovery only. Does not change the native Heat Meter formula."""

from dataclasses import dataclass, field
from os import environ


@dataclass(frozen=True)
class RankingConfig:
    enabled: bool = environ.get("COMMUNITY_RANKING_ENABLED", "1").lower() in (
        "1",
        "true",
        "yes",
    )
    refresh_seconds: int = 900
    max_age_seconds: int = 3600
    generation_retention_seconds: int = 14400
    history_days: int = 45
    max_query_chars: int = 128
    max_query_tokens: int = 12
    max_search_grams: int = 64
    max_index_grams: int = 256
    max_offset: int = 1000000
    confidence_prior: float = 4.0
    growth_prior_members: float = 50.0
    growth_min_days: int = 3
    size_normalization_members: int = 100000
    heat_recency_days: float = 5.0
    engagement_authors_scale: float = 6.0
    engagement_posts_scale: float = 25.0
    fuzzy_min_dice: float = 0.4
    search_min_relevance: float = 26.0
    max_affinity_points: float = 2.0
    participant_day_cap_seconds: int = 1800
    participant_day_threshold_seconds: int = 60
    posts_per_author_day_cap: int = 3
    max_source_ms: int = 10000
    projection_concurrency: int = 3
    diversity_penalty: float = 0.6
    diversity_max_penalty: float = 3.0
    exploration_points: float = 3.0
    weights: dict = field(
        default_factory=lambda: dict(
            heat=0.30,
            engagement=0.20,
            completeness=0.20,
            membership=0.15,
            consistency=0.10,
            emerging=0.05,
        )
    )
    completeness_weights: dict = field(
        default_factory=lambda: dict(
            theme=0.30,
            name=0.15,
            icon=0.15,
            banner=0.15,
            description=0.15,
            organization=0.10,
        )
    )
    default_color: str = "#1B1C43"


CONFIG = RankingConfig()
