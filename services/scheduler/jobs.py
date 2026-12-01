"""Background jobs: RSS aggregation and scheduled digest delivery."""

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timedelta

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db import crud
from db.models import User, utcnow
from healthcheck import touch_heartbeat
from services.delivery import deliver_digest
from services.fetcher.rss_client import DEFAULT_FEEDS, FeedSource, ingest_feeds
from services.summarizer.digest_service import cache_key, get_or_generate_digest
from services.summarizer.gemini_client import GeminiSummarizer, SummarizationError

logger = logging.getLogger(__name__)

SessionFactory = async_sessionmaker[AsyncSession]

# Guards against sending twice if the minute-job runs twice for the same minute (e.g. after a misfire).
DUPLICATE_DELIVERY_WINDOW = timedelta(minutes=10)
DELIVERY_CONCURRENCY = 10


async def fetch_and_store_rss_news(
    session_factory: SessionFactory,
    sources: tuple[FeedSource, ...] | list[FeedSource] = DEFAULT_FEEDS,
) -> int:
    """Job 1 (every 30 min): ingest all configured RSS feeds into the database."""
    try:
        async with session_factory() as db:
            return await ingest_feeds(db, sources=sources)
    except Exception:  # noqa: BLE001 - a failed run must not stop the scheduler
        logger.exception("RSS aggregation failed")
        return 0


async def cleanup_old_data(
    session_factory: SessionFactory,
    news_retention_days: int = 14,
    digest_retention_days: int = 30,
    log_retention_days: int = 30,
) -> tuple[int, int, int]:
    """Job 3 (daily): prune old news, digests, and delivery logs, then optimize SQLite."""
    try:
        async with session_factory() as db:
            deleted = await crud.prune_old_data(
                db, news_retention_days, digest_retention_days, log_retention_days
            )
            await crud.optimize_db(db)
            logger.info(
                "Data cleanup finished: pruned %d news, %d digests, %d logs",
                deleted[0],
                deleted[1],
                deleted[2],
            )
            return deleted
    except Exception:  # noqa: BLE001
        logger.exception("Data cleanup job failed")
        return (0, 0, 0)


# Digests are generated this long before delivery and cached (daily cache TTL is 60 min), so a slow
# or failing Gemini call never delays sending, and a failed pre-generation leaves delivery a retry.
PREGENERATE_LEAD = timedelta(minutes=10)


def _ua_groups(users: list[User]) -> dict[tuple[str, str], list[User]]:
    """Users with identical categories (and tech subcategories, and timezone) share one digest -> one Gemini call."""
    groups: dict[tuple[str, str], list[User]] = defaultdict(list)
    for user in users:
        key = cache_key(user.category_list, "daily", tech_subcategories=user.tech_subcategory_list)
        groups[(key, user.timezone)].append(user)
    return groups


def _world_groups(
    users: list[User], ua_headlines: dict[int, tuple[str, ...]]
) -> dict[tuple[str, str, tuple[str, ...]], list[User]]:
    """World digests are shared only by users who also got the same Ukrainian headlines (exclusions)."""
    groups: dict[tuple[str, str, tuple[str, ...]], list[User]] = defaultdict(list)
    for user in users:
        if not user.is_world_active:
            continue
        w_key = cache_key(
            user.world_category_list, "daily", tech_subcategories=user.tech_subcategory_list, scope="world"
        )
        groups[(w_key, user.timezone, ua_headlines.get(user.id, ()))].append(user)
    return groups


async def pregenerate_scheduled_digests(
    session_factory: SessionFactory,
    summarizer: GeminiSummarizer,
    now_utc: datetime | None = None,
    lead: timedelta = PREGENERATE_LEAD,
) -> int:
    """Job (every minute): generate and cache the digests of users due in `lead`. Sends nothing.

    Uses the delivery moment as `now`, so the cached digests carry the same date and cache keys
    that `check_and_send_scheduled_digests` will look up. Returns the number of digests generated.
    """
    at_utc = (now_utc or utcnow()) + lead
    try:
        async with session_factory() as db:
            due = await crud.get_due_users(db, at_utc)
    except Exception:  # noqa: BLE001
        logger.exception("Could not query users for pre-generation")
        return 0
    if not due:
        return 0

    generated = 0
    ua_headlines: dict[int, tuple[str, ...]] = {}
    for (_, timezone), users in _ua_groups(due).items():
        try:
            async with session_factory() as db:
                result = await get_or_generate_digest(
                    db, summarizer, users[0].category_list, "daily", timezone, at_utc,
                    tech_subcategories=users[0].tech_subcategory_list,
                )
        except Exception:  # noqa: BLE001 - delivery will retry and log the failure per user
            logger.warning("Pre-generation of a digest failed; delivery will retry", exc_info=True)
            continue
        generated += result.digest_id is not None and not result.from_cache
        for user in users:
            ua_headlines[user.id] = result.headlines

    for (_, timezone, exclude), users in _world_groups(due, ua_headlines).items():
        try:
            async with session_factory() as db:
                result = await get_or_generate_digest(
                    db, summarizer, users[0].world_category_list, "daily", timezone, at_utc,
                    tech_subcategories=users[0].tech_subcategory_list, scope="world", exclude_headlines=exclude,
                )
        except Exception:  # noqa: BLE001
            logger.warning("Pre-generation of a world digest failed; delivery will retry", exc_info=True)
            continue
        generated += result.digest_id is not None and not result.from_cache

    logger.info("Pre-generated %d digest(s) for %d user(s) due at %s UTC", generated, len(due), at_utc.strftime("%H:%M"))
    return generated


async def check_and_send_scheduled_digests(
    bot: Bot,
    session_factory: SessionFactory,
    summarizer: GeminiSummarizer,
    now_utc: datetime | None = None,
) -> int:
    """Job 2 (every minute): deliver digests to active users whose local delivery time is now.

    Returns the number of successfully delivered digests.
    """
    touch_heartbeat()
    now_utc = now_utc or utcnow()
    try:
        async with session_factory() as db:
            due = await crud.get_due_users(db, now_utc)
            due = [u for u in due if not await crud.was_delivered_since(db, u.id, now_utc - DUPLICATE_DELIVERY_WINDOW)]
    except Exception:  # noqa: BLE001
        logger.exception("Could not query due users")
        return 0
    if not due:
        return 0

    logger.info("Delivering scheduled digests to %d user(s)", len(due))

    groups = _ua_groups(due)

    semaphore = asyncio.Semaphore(DELIVERY_CONCURRENCY)
    delivered = 0
    # Headlines each user got in the Ukrainian digest: their world digest must not repeat those events.
    ua_headlines: dict[int, tuple[str, ...]] = {}

    async def send_to(user: User, text: str, digest_id: int | None) -> bool:
        async with semaphore:
            try:
                async with session_factory() as db:
                    return await deliver_digest(bot, db, user.id, text, digest_id) == "sent"
            except Exception:  # noqa: BLE001 - one user's failure must not affect the others
                logger.exception("Delivery to user %s crashed", user.id)
                return False

    for (_, timezone), users in groups.items():
        try:
            async with session_factory() as db:
                result = await get_or_generate_digest(
                    db,
                    summarizer,
                    users[0].category_list,
                    "daily",
                    timezone,
                    now_utc,
                    tech_subcategories=users[0].tech_subcategory_list,
                )
        except SummarizationError:
            logger.exception("Digest generation failed; %d user(s) skipped", len(users))
            async with session_factory() as db:
                for user in users:
                    await crud.log_delivery(db, user.id, None, "failed")
            continue
        except Exception:  # noqa: BLE001
            logger.exception("Unexpected error while generating digest")
            continue

        for user in users:
            ua_headlines[user.id] = result.headlines
        results = await asyncio.gather(*(send_to(u, result.text, result.digest_id) for u in users))
        delivered += sum(results)

    world_due = [u for u in due if u.is_world_active]
    if world_due:
        logger.info("Delivering scheduled world digests to %d user(s)", len(world_due))
        world_groups = _world_groups(world_due, ua_headlines)

        for (_, timezone, exclude), w_users in world_groups.items():
            try:
                async with session_factory() as db:
                    w_result = await get_or_generate_digest(
                        db,
                        summarizer,
                        w_users[0].world_category_list,
                        "daily",
                        timezone,
                        now_utc,
                        tech_subcategories=w_users[0].tech_subcategory_list,
                        scope="world",
                        exclude_headlines=exclude,
                    )
            except SummarizationError:
                logger.exception("World digest generation failed; %d user(s) skipped", len(w_users))
                async with session_factory() as db:
                    for user in w_users:
                        await crud.log_delivery(db, user.id, None, "failed")
                continue
            except Exception:  # noqa: BLE001
                logger.exception("Unexpected error while generating world digest")
                continue

            await asyncio.gather(*(send_to(u, w_result.text, w_result.digest_id) for u in w_users))

    logger.info("Scheduled delivery finished: %d/%d sent", delivered, len(due))
    return delivered
