"""Digest generation with caching: ties together news selection, Gemini and rendering."""

import asyncio
import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from core.categories import ALL_CATEGORY_KEYS, TECH_SUBCATEGORY_KEYS
from db import crud
from db.models import utcnow
from services.summarizer.formatter import extract_headlines, render_digest, render_empty_digest
from services.summarizer.fallback import FALLBACK_NOTICE, _tokens, build_fallback_topics
from services.summarizer.gemini_client import GeminiSummarizer, SummarizationError, Topic
from services.summarizer.prompts import MAX_CONTEXT_ITEMS

logger = logging.getLogger(__name__)

Mode = Literal["daily", "now"]


@dataclass(frozen=True, slots=True)
class DigestProfile:
    window_hours: int
    cache_ttl: timedelta
    group_prefix: str
    window_label: str


PROFILES: dict[Mode, DigestProfile] = {
    # Scheduled digest: the past 24 hours; shared between users with the same categories.
    "daily": DigestProfile(24, timedelta(minutes=60), "", "за добу"),
    # On-demand /now: the past 4 hours; cached briefly so repeated requests don't hit Gemini.
    "now": DigestProfile(4, timedelta(minutes=30), "now:", "за останні 4 години"),
}


@dataclass(frozen=True, slots=True)
class DigestResult:
    text: str  # Telegram HTML
    digest_id: int | None  # None for the "no news" notice (not stored)
    from_cache: bool

    @property
    def headlines(self) -> tuple[str, ...]:
        """Headlines shown in this digest; passed as `exclude_headlines` to the world digest."""
        return tuple(extract_headlines(self.text))


# Safety net on top of the prompt instruction: a world topic is dropped as a repeat only when its
# headline shares at least this many word stems, and this share of the shorter headline, with an
# already-covered one. Both headlines are written in Ukrainian by the same model, so a repeated
# event reads very similarly; the thresholds are strict so related-but-different events survive.
REPEAT_MIN_SHARED = 3
REPEAT_MIN_RATIO = 0.6


def _is_repeat(headline: str, covered_tokens: Sequence[set[str]]) -> bool:
    tokens = _tokens(headline)
    for other in covered_tokens:
        shared = len(tokens & other)
        if shared >= REPEAT_MIN_SHARED and shared / min(len(tokens), len(other)) >= REPEAT_MIN_RATIO:
            return True
    return False


def drop_repeated_topics(topics: Sequence[Topic], exclude_headlines: Sequence[str]) -> list[Topic]:
    covered = [_tokens(h) for h in exclude_headlines]
    kept = [t for t in topics if not _is_repeat(t.headline, covered)]
    if len(kept) < len(topics):
        logger.info("Dropped %d topic(s) already covered by the Ukrainian digest", len(topics) - len(kept))
    return kept


def _exclusion_suffix(exclude_headlines: Sequence[str]) -> str:
    """Cache-key suffix: the same world digest can be shared only by readers with the same exclusions."""
    if not exclude_headlines:
        return ""
    digest = hashlib.sha1("\n".join(sorted(set(exclude_headlines))).encode("utf-8")).hexdigest()[:12]
    return f"|x:{digest}"


# One lock per cache key: users scheduled in the same minute share a single Gemini call.
_locks: dict[str, asyncio.Lock] = {}


def _normalize(categories: Sequence[str]) -> list[str]:
    return [c for c in ALL_CATEGORY_KEYS if c in set(categories)]


def cache_key(
    categories: Sequence[str],
    mode: Mode,
    tech_subcategories: Sequence[str] | None = None,
    scope: str = "ua",
) -> str:
    cats = _normalize(categories)
    group = "all" if len(cats) == len(ALL_CATEGORY_KEYS) else crud.make_category_group(cats)
    if "technology" in cats and tech_subcategories is not None:
        valid_sub = sorted(set(k for k in tech_subcategories if k in TECH_SUBCATEGORY_KEYS))
        if len(valid_sub) < len(TECH_SUBCATEGORY_KEYS):
            group = f"{group}[tech:{','.join(valid_sub)}]"
    scope_prefix = "world:" if scope == "world" else ""
    return f"{scope_prefix}{PROFILES[mode].group_prefix}{group}"


async def get_or_generate_digest(
    db: AsyncSession,
    summarizer: GeminiSummarizer,
    categories: Sequence[str],
    mode: Mode = "daily",
    timezone: str = "Europe/Kyiv",
    now_utc: datetime | None = None,
    tech_subcategories: Sequence[str] | None = None,
    scope: str = "ua",
    exclude_headlines: Sequence[str] = (),
) -> DigestResult:
    """Return a fresh cached digest or generate one.

    `exclude_headlines`: events the reader already got in their Ukrainian digest (its
    `DigestResult.headlines`); used for the world digest so the same event isn't sent twice.

    Raises `SummarizationError` if Gemini fails after all retries.
    """
    profile = PROFILES[mode]
    cats = _normalize(categories)
    now_utc = now_utc or utcnow()
    target_date = now_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(timezone)).date()

    if not cats:
        return DigestResult(render_empty_digest(target_date, profile.window_label, scope=scope), None, False)

    exclude_headlines = tuple(exclude_headlines)
    key = cache_key(cats, mode, tech_subcategories=tech_subcategories, scope=scope) + _exclusion_suffix(
        exclude_headlines
    )
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        cached = await crud.get_fresh_digest(db, target_date, key, profile.cache_ttl, now_utc)
        if cached:
            return DigestResult(cached.content, cached.id, True)

        # Only the newest MAX_CONTEXT_ITEMS reach the prompt, so don't load the rest of the window.
        items = await crud.get_news_since(
            db, now_utc - timedelta(hours=profile.window_hours), cats, limit=MAX_CONTEXT_ITEMS, scope=scope
        )
        if not items:
            return DigestResult(render_empty_digest(target_date, profile.window_label, scope=scope), None, False)

        try:
            if exclude_headlines:
                topics = await summarizer.generate_topics(
                    items,
                    cats,
                    profile.window_hours,
                    tech_subcategories=tech_subcategories,
                    scope=scope,
                    exclude_headlines=exclude_headlines,
                )
            else:
                topics = await _generate_without_exclusions(
                    summarizer, items, cats, profile.window_hours, tech_subcategories, scope
                )
        except SummarizationError as exc:
            # Gemini is down/overloaded: serve plain headlines instead of failing. Not cached, so the
            # next request tries Gemini again.
            fallback_topics = drop_repeated_topics(build_fallback_topics(items, cats), exclude_headlines)
            fallback_text = render_digest(
                fallback_topics, items, cats, target_date, notice=FALLBACK_NOTICE, scope=scope
            )
            if fallback_text is None:
                raise
            logger.warning("Gemini unavailable (%s); serving extractive fallback digest (key=%s)", exc, key)
            return DigestResult(fallback_text, None, False)
        if exclude_headlines:
            topics = drop_repeated_topics(topics, exclude_headlines)
        text = render_digest(topics, items, cats, target_date, scope=scope)
        if text is None:
            # Gemini found nothing significant (or nothing valid): calm notice, not cached.
            return DigestResult(render_empty_digest(target_date, profile.window_label, scope=scope), None, False)

        digest = await crud.save_digest(db, target_date, text, key)
        logger.info("Generated digest %s (%d topics, key=%s)", digest.id, len(topics), key)
        return DigestResult(text, digest.id, False)


async def _generate_without_exclusions(
    summarizer: GeminiSummarizer,
    items: Sequence,
    cats: Sequence[str],
    window_hours: int,
    tech_subcategories: Sequence[str] | None,
    scope: str,
) -> list[Topic]:
    # Older summarizer doubles in tests don't accept every keyword argument.
    try:
        return await summarizer.generate_topics(
            items, cats, window_hours, tech_subcategories=tech_subcategories, scope=scope
        )
    except TypeError:
        try:
            return await summarizer.generate_topics(items, cats, window_hours, tech_subcategories=tech_subcategories)
        except TypeError:
            return await summarizer.generate_topics(items, cats, window_hours)
