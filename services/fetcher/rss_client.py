"""Async RSS ingestion: fetch feeds concurrently, normalize, enrich and store news items."""

import asyncio
import logging
import re
from calendar import timegm
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
import feedparser
from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from sqlalchemy.ext.asyncio import AsyncSession

from db import crud
from db.crud import NewsItemData
from db.models import utcnow
from services.fetcher.categorizer import infer_category
from services.fetcher.extractor import build_summary, extract_from_html_snippet
from services.fetcher.http_client import FEED_ACCEPT, USER_AGENT, create_http_session

logger = logging.getLogger(__name__)

MAX_FEED_BYTES = 5 * 1024 * 1024
FEED_FETCH_CONCURRENCY = 6
ENRICH_CONCURRENCY = 3  # each slot may hold an article page plus its lxml tree
INGEST_BATCH_SIZE = 25

# Entity declarations can only live in the DTD, i.e. in the prolog before the first element.
_FIRST_ELEMENT_RE = re.compile(rb"<[A-Za-z_]")
_ENTITY_DECL_RE = re.compile(rb"<!\s*ENTITY", re.IGNORECASE)


def declares_xml_entities(content: bytes) -> bool:
    """Whether the document declares XML entities (XXE, billion laughs), like defusedxml forbids.

    Only the prolog is scanned, so this is cheap compared with building a full defusedxml tree that
    feedparser would then parse a second time. Multi-byte encodings (UTF-16/32, rare for feeds) can't
    be scanned as bytes and go through the full defusedxml check instead.
    """
    if b"\x00" in content[:4]:
        try:
            SafeET.fromstring(content)
        except DefusedXmlException:
            return True
        except SafeET.ParseError:
            pass  # malformed but not malicious: feedparser is tolerant, let it try
        return False
    first_element = _FIRST_ELEMENT_RE.search(content)
    prolog = content[: first_element.start()] if first_element else content
    return _ENTITY_DECL_RE.search(prolog) is not None


@dataclass(frozen=True, slots=True)
class FeedSource:
    name: str
    url: str
    default_category: str | None = None
    scope: str = "ua"


DEFAULT_FEEDS: tuple[FeedSource, ...] = (
    # Ukrainian feeds
    FeedSource("Суспільне", "https://suspilne.media/rss/all.rss", scope="ua"),
    FeedSource("BBC Україна", "https://feeds.bbci.co.uk/ukrainian/rss.xml", scope="ua"),
    FeedSource("Українська правда", "https://www.pravda.com.ua/rss/", scope="ua"),
    # No default category: the item's section tag routes it to finance or economy (see categorizer).
    FeedSource("Економічна правда", "https://www.epravda.com.ua/rss/", scope="ua"),
    FeedSource("Наука.ua", "https://nauka.ua/rss", default_category="science", scope="ua"),
    FeedSource("Читомо", "https://chytomo.com/feed/", default_category="culture", scope="ua"),
    FeedSource("Vertigo", "https://vertigo.com.ua/feed/", default_category="culture", scope="ua"),
    FeedSource("ТаблоID", "https://tabloid.pravda.com.ua/rss/", default_category="showbiz", scope="ua"),
    FeedSource("Mezha.Media", "https://mezha.media/feed/", default_category="technology", scope="ua"),
    FeedSource("AIN.UA", "https://ain.ua/feed/", default_category="technology", scope="ua"),
    FeedSource("DOU", "https://dou.ua/feed/", default_category="technology", scope="ua"),
    # World feeds (English sources)
    FeedSource("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml", scope="world"),
    FeedSource("The Guardian", "https://www.theguardian.com/world/rss", scope="world"),
    FeedSource("DW World", "https://rss.dw.com/rdf/rss-en-world", scope="world"),
    FeedSource("CNBC Economy", "https://www.cnbc.com/id/20910258/device/rss/rss.html", default_category="economy", scope="world"),
    FeedSource("Yahoo Finance", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC&region=US&lang=en-US", default_category="finance", scope="world"),
    FeedSource("Nature News", "https://www.nature.com/nature.rss", default_category="science", scope="world"),
    FeedSource("Phys.org", "https://phys.org/rss-feed/", default_category="science", scope="world"),
    FeedSource("BBC Culture", "https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml", default_category="culture", scope="world"),
    FeedSource("Variety", "https://variety.com/feed/", default_category="showbiz", scope="world"),
    FeedSource("The Verge", "https://www.theverge.com/rss/index.xml", default_category="technology", scope="world"),
    FeedSource("TechCrunch", "https://techcrunch.com/feed/", default_category="technology", scope="world"),
    FeedSource("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index", default_category="technology", scope="world"),
    FeedSource("Wired", "https://www.wired.com/feed/rss", default_category="technology", scope="world"),
)


@dataclass(slots=True)
class RawEntry:
    url: str
    title: str
    source: str
    published_at: datetime  # naive UTC
    snippet_html: str | None
    tags: list[str]
    default_category: str | None = None
    scope: str = "ua"


_TRACKING_PREFIXES = ("utm_", "at_")
_TRACKING_PARAMS = {"fbclid", "gclid", "ref", "ocid"}


def normalize_url(url: str) -> str:
    """Strip tracking query params and fragments so the same article hashes identically."""
    parts = urlsplit(url.strip())
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING_PREFIXES) and k.lower() not in _TRACKING_PARAMS
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def entry_published_utc(entry: feedparser.FeedParserDict) -> datetime:
    """Publish date normalized to naive UTC; falls back to now when the feed gives none."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        # feedparser normalizes parsed dates to UTC struct_time
        return datetime.fromtimestamp(timegm(parsed), tz=timezone.utc).replace(tzinfo=None)
    return utcnow()


def parse_feed_bytes(content: bytes, source: FeedSource) -> list[RawEntry]:
    """Validate XML safely (defusedxml), then parse with feedparser."""
    if declares_xml_entities(content):
        logger.warning("Rejected unsafe XML from %s", source.name)
        return []

    parsed = feedparser.parse(content)
    entries: list[RawEntry] = []
    for e in parsed.entries:
        link, title = e.get("link"), (e.get("title") or "").strip()
        if not link or not title:
            continue
        content_list = e.get("content") or []
        snippet = e.get("summary") or (content_list[0].get("value") if content_list else None)
        entries.append(
            RawEntry(
                url=normalize_url(link),
                title=title,
                source=source.name,
                published_at=entry_published_utc(e),
                snippet_html=snippet,
                tags=[t.get("term", "") for t in e.get("tags", []) if t.get("term")],
                default_category=source.default_category,
                scope=source.scope,
            )
        )
    return entries


# The UA is set per request too, so feeds identify honestly even on a caller-supplied session.
FEED_HEADERS = {"User-Agent": USER_AGENT, "Accept": FEED_ACCEPT}
FEED_TIMEOUT = aiohttp.ClientTimeout(total=20)
FEED_MAX_ATTEMPTS = 3
FEED_RETRY_BASE_DELAY = 2.0  # seconds, doubled on each further attempt
FEED_MAX_RETRY_AFTER = 30.0
# 403 is included because CDN bot checks are probabilistic: a blocked request often passes on retry.
RETRYABLE_STATUSES = frozenset({403, 408, 425, 429, 500, 502, 503, 504})

# Feed URL -> (ETag, Last-Modified) of its last 200 response, sent back as a conditional GET so an
# unchanged feed costs the publisher (and us) a bodyless 304 instead of a full download and parse.
_feed_validators: dict[str, tuple[str | None, str | None]] = {}


class FeedHTTPError(Exception):
    """Non-success HTTP status from a feed; a short message instead of aiohttp's full header dump."""

    def __init__(self, url: str, status: int, headers: Mapping[str, str]) -> None:
        self.url = url
        self.status = status
        self.server = headers.get("Server") or headers.get("X-Served-By") or "?"
        self.retry_after = _parse_retry_after(headers.get("Retry-After"))
        super().__init__(f"HTTP {status} from {urlsplit(url).netloc} (server: {self.server})")


def _parse_retry_after(value: str | None) -> float | None:
    if value and value.strip().isdigit():
        return min(float(value.strip()), FEED_MAX_RETRY_AFTER)
    return None


async def _download_feed(http: aiohttp.ClientSession, source: FeedSource) -> bytes | None:
    """GET the feed once. Returns None when the server answers 304 Not Modified."""
    headers = dict(FEED_HEADERS)
    etag, last_modified = _feed_validators.get(source.url, (None, None))
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    async with http.get(source.url, headers=headers, timeout=FEED_TIMEOUT) as resp:
        if resp.status == 304 and (etag or last_modified):
            return None
        if resp.status != 200:
            raise FeedHTTPError(source.url, resp.status, resp.headers)
        # StreamReader.read(n) may return a partial body, so read chunks until EOF (bounded).
        chunks: list[bytes] = []
        size = 0
        async for chunk in resp.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > MAX_FEED_BYTES:
                raise ValueError(f"Feed {source.name} exceeds {MAX_FEED_BYTES} bytes")
            chunks.append(chunk)
        validators = (resp.headers.get("ETag"), resp.headers.get("Last-Modified"))
    if any(validators):
        _feed_validators[source.url] = validators
    else:
        _feed_validators.pop(source.url, None)
    return b"".join(chunks)


async def fetch_feed(http: aiohttp.ClientSession, source: FeedSource) -> list[RawEntry]:
    """Fetch and parse one feed, retrying transient failures (incl. CDN 403s) with backoff."""
    for attempt in range(1, FEED_MAX_ATTEMPTS + 1):
        try:
            content = await _download_feed(http, source)
            break
        except FeedHTTPError as exc:
            if exc.status not in RETRYABLE_STATUSES or attempt == FEED_MAX_ATTEMPTS:
                raise
            error: Exception = exc
            delay = exc.retry_after
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError) as exc:
            if attempt == FEED_MAX_ATTEMPTS:
                raise
            error, delay = exc, None
        if delay is None:
            delay = FEED_RETRY_BASE_DELAY * 2 ** (attempt - 1)
        logger.warning(
            "Feed %s attempt %d/%d failed (%s); retrying in %.1fs",
            source.name, attempt, FEED_MAX_ATTEMPTS, str(error) or repr(error), delay,
        )
        await asyncio.sleep(delay)

    if content is None:
        logger.debug("Feed %s not modified", source.name)
        return []
    return await asyncio.to_thread(parse_feed_bytes, content, source)


async def fetch_all_feeds(http: aiohttp.ClientSession, sources: tuple[FeedSource, ...] | list[FeedSource]) -> list[RawEntry]:
    """Fetch all feeds concurrently with bounded concurrency; a failing feed never blocks the others."""
    semaphore = asyncio.Semaphore(FEED_FETCH_CONCURRENCY)

    async def _bounded_fetch(source: FeedSource) -> list[RawEntry]:
        async with semaphore:
            return await fetch_feed(http, source)

    results = await asyncio.gather(*(_bounded_fetch(s) for s in sources), return_exceptions=True)
    entries: list[RawEntry] = []
    for source, result in zip(sources, results):
        if isinstance(result, BaseException):
            logger.error("Feed %s failed: %s", source.name, result if isinstance(result, FeedHTTPError) else repr(result))
            continue
        logger.info("Feed %s: %d entries", source.name, len(result))
        entries.extend(result)
    return entries


async def ingest_feeds(
    db: AsyncSession,
    sources: tuple[FeedSource, ...] | list[FeedSource] = DEFAULT_FEEDS,
    http: aiohttp.ClientSession | None = None,
) -> int:
    """Fetch feeds and store unseen entries. Returns the number of newly inserted items."""
    own_http = http is None
    http = http or create_http_session()
    try:
        entries = await fetch_all_feeds(http, sources)

        unique: dict[str, RawEntry] = {}
        for entry in entries:
            unique.setdefault(entry.url, entry)
        known = await crud.get_existing_urls(db, list(unique))
        fresh = [e for url, e in unique.items() if url not in known]
        if not fresh:
            logger.info("No new entries")
            return 0

        # Only new entries are enriched, so article pages are fetched at most once.
        # Deep extraction (fetching the article HTML) is skipped for entries older than 48h to prevent OOM on cold start.
        cutoff = utcnow() - timedelta(hours=48)
        semaphore = asyncio.Semaphore(ENRICH_CONCURRENCY)

        async def to_item(entry: RawEntry) -> NewsItemData:
            if entry.published_at >= cutoff:
                async with semaphore:
                    summary = await build_summary(http, entry.url, entry.snippet_html)
            else:
                summary = extract_from_html_snippet(entry.snippet_html)
            category = entry.default_category or infer_category(entry.title, summary, entry.tags)
            return NewsItemData(
                url=entry.url,
                title=entry.title,
                source=entry.source,
                published_at=entry.published_at,
                category=category,
                summary=summary or None,
                scope=entry.scope,
            )

        inserted = 0
        for i in range(0, len(fresh), INGEST_BATCH_SIZE):
            chunk = fresh[i : i + INGEST_BATCH_SIZE]
            items = await asyncio.gather(*(to_item(e) for e in chunk))
            inserted += await crud.add_news_items(db, items)

        logger.info("Ingested %d new news items (%d candidates)", inserted, len(fresh))
        return inserted
    finally:
        if own_http:
            await http.close()
