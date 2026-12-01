"""APScheduler initialisation (AsyncIOScheduler running inside the bot's event loop)."""

from datetime import datetime, timezone

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from core.config import Settings
from services.fetcher.rss_client import FeedSource
from services.scheduler.jobs import (
    SessionFactory,
    check_and_send_scheduled_digests,
    cleanup_old_data,
    fetch_and_store_rss_news,
    pregenerate_scheduled_digests,
)
from services.summarizer.gemini_client import GeminiSummarizer


def create_scheduler(
    settings: Settings,
    bot: Bot,
    session_factory: SessionFactory,
    summarizer: GeminiSummarizer,
) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=timezone.utc)
    feed_sources = [
        FeedSource(name=f.name, url=f.url, default_category=f.default_category, scope=f.scope)
        for f in settings.rss_feeds
    ]

    scheduler.add_job(
        fetch_and_store_rss_news,
        trigger="interval",
        minutes=settings.fetch_interval_minutes,
        args=[session_factory, feed_sources],
        id="fetch_rss",
        max_instances=1,
        coalesce=True,
        # Startup (DB init, bot commands) can take seconds; the default 1s grace would skip the first run.
        misfire_grace_time=300,
        next_run_time=datetime.now(timezone.utc),  # populate the DB right at startup
    )
    scheduler.add_job(
        check_and_send_scheduled_digests,
        trigger="cron",
        minute="*",
        args=[bot, session_factory, summarizer],
        id="send_digests",
        # Each run serves only the users due in its own minute, so runs may overlap: a slow minute
        # (Gemini retries on a cache miss) must not make the next minute's users be skipped.
        max_instances=3,
        coalesce=True,
        misfire_grace_time=30,
    )
    scheduler.add_job(
        pregenerate_scheduled_digests,
        trigger="cron",
        minute="*",
        args=[session_factory, summarizer],
        id="pregenerate_digests",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=30,
    )
    scheduler.add_job(
        cleanup_old_data,
        trigger="cron",
        hour=3,
        minute=0,
        args=[session_factory],
        id="cleanup_data",
        max_instances=1,
        coalesce=True,
    )
    return scheduler
