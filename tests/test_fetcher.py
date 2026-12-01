from datetime import datetime

from services.fetcher.categorizer import infer_category
from services.fetcher.extractor import extract_from_html_snippet, truncate_paragraphs
from services.fetcher.rss_client import FeedSource, ingest_feeds, normalize_url, parse_feed_bytes

SRC = FeedSource("Test", "https://example.com/rss")

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>T</title>
<item><title>Росія атакувала Київ ракетами</title>
<link>https://example.com/a?at_medium=RSS&amp;id=5#frag</link>
<description>&lt;p&gt;Ракетний обстріл столиці.&lt;/p&gt;</description>
<pubDate>Thu, 22 Oct 2026 13:00:00 +0300</pubDate></item>
<item><title></title><link>https://example.com/empty</link></item>
</channel></rss>""".encode()

XXE = b"""<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>
<rss version="2.0"><channel><item><title>&x;</title><link>https://e.com/1</link></item></channel></rss>"""


def test_normalize_url_strips_tracking():
    assert normalize_url("https://x.com/a?at_medium=RSS&utm_source=y&id=5#f") == "https://x.com/a?id=5"


def test_parse_feed_normalizes_date_to_utc():
    entries = parse_feed_bytes(RSS, SRC)
    assert len(entries) == 1  # entry without a title is dropped
    assert entries[0].url == "https://example.com/a?id=5"
    assert entries[0].published_at == datetime(2026, 10, 22, 10, 0)  # 13:00 +03:00


def test_parse_feed_rejects_xxe():
    assert parse_feed_bytes(XXE, SRC) == []


def test_entity_check_rejects_dtd_entities_only():
    from services.fetcher.rss_client import declares_xml_entities

    laughs = b'<?xml version="1.0"?>\n<!DOCTYPE r [\n  <!entity a "aaaa">\n]>\n<rss><channel/></rss>'
    assert declares_xml_entities(laughs)
    assert declares_xml_entities(XXE.decode().encode("utf-16"))  # multi-byte encodings use defusedxml
    # A plain DOCTYPE without entities is fine, and so is article text that merely mentions <!ENTITY.
    netscape = b'<?xml version="1.0"?><!DOCTYPE rss PUBLIC "-//Netscape//DTD RSS 0.91//EN" "x.dtd"><rss/>'
    assert not declares_xml_entities(netscape)
    assert not declares_xml_entities(RSS.replace(b"</description>", b"&lt;!ENTITY x&gt; <![CDATA[<!ENTITY y>]]></description>"))
    utf16_feed = RSS.decode().replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16")
    assert len(parse_feed_bytes(utf16_feed, SRC)) == 1


def test_extractor_strips_html_and_truncates():
    assert extract_from_html_snippet("<p>Hello <b>world</b></p>") == "Hello world"
    text = "\n".join(["Речення одне. Речення два."] * 10)
    assert len(truncate_paragraphs(text).split("\n")) == 3
    assert len(truncate_paragraphs("слово " * 300)) <= 701


def test_extractor_snippet_drops_scripts_and_keeps_paragraphs():
    html = (
        "<script>var ad = 1;</script><style>p{color:red}</style><!-- tracking -->"
        "<p><b>Київ</b>, 5 травня &amp; далі</p><p>Другий&nbsp;абзац<br/>рядок</p>"
        '<img src="x.jpg">'
    )
    assert extract_from_html_snippet(html) == "Київ, 5 травня & далі\nДругий абзац\nрядок"
    assert extract_from_html_snippet("&lt;p&gt;Подвійно екрановано&lt;/p&gt;") == "Подвійно екрановано"
    assert extract_from_html_snippet(None) == ""


async def test_fetch_article_text_respects_max_bytes():
    from unittest.mock import AsyncMock, MagicMock
    from services.fetcher.extractor import fetch_article_text

    async def fake_iter_chunked(size):
        for _ in range(50):
            yield b"x" * (64 * 1024)

    resp = MagicMock()
    resp.status = 200
    resp.content.iter_chunked = fake_iter_chunked
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=resp)
    session.get.return_value.__aexit__ = AsyncMock(return_value=None)

    text = await fetch_article_text(session, "https://example.com/huge")
    assert isinstance(text, str)


def test_categorizer():
    assert infer_category("ЗСУ відбили наступ, обстріл Харкова") == "war"
    assert infer_category("НБУ знизив облікову ставку, інфляція сповільнилась") == "economy"
    assert infer_category("Вчені NASA зробили відкриття про галактики") == "science"
    assert infer_category("Зірки Голлівуду та скандал на весіллі") == "showbiz"
    assert infer_category("Щось нейтральне") is None
    assert infer_category("x", tags=["Культура"]) == "culture"
    assert infer_category("x", tags=["Наука"]) == "science"
    assert infer_category("x", tags=["Шоубіз"]) == "showbiz"


async def test_ingest_feeds_dedups(session, monkeypatch):
    from services.fetcher import rss_client

    async def fake_fetch_all(http, sources):
        return parse_feed_bytes(RSS, SRC)

    async def fake_summary(http, url, snippet):
        return "Ракетний обстріл столиці."

    monkeypatch.setattr(rss_client, "fetch_all_feeds", fake_fetch_all)
    monkeypatch.setattr(rss_client, "build_summary", fake_summary)

    class DummyHttp:
        async def close(self): ...

    assert await ingest_feeds(session, [SRC], http=DummyHttp()) == 1
    assert await ingest_feeds(session, [SRC], http=DummyHttp()) == 0


async def test_ingest_feeds_assigns_default_category(session, monkeypatch):
    from sqlalchemy import select
    from db.models import NewsItem
    from services.fetcher import rss_client

    tech_src = FeedSource("TechSrc", "https://example.com/tech", default_category="technology")
    tech_rss = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>T</title>
<item><title>Простий нейтральний заголовок без ключових слів</title>
<link>https://example.com/item-tech-1</link>
<description>Опис</description>
<pubDate>Thu, 22 Oct 2026 13:00:00 +0300</pubDate></item>
</channel></rss>""".encode("utf-8")

    async def fake_fetch_all(http, sources):
        return parse_feed_bytes(tech_rss, tech_src)

    async def fake_summary(http, url, snippet):
        return "Текст опису."

    monkeypatch.setattr(rss_client, "fetch_all_feeds", fake_fetch_all)
    monkeypatch.setattr(rss_client, "build_summary", fake_summary)

    class DummyHttp:
        async def close(self): ...

    assert await ingest_feeds(session, [tech_src], http=DummyHttp()) == 1
    item = (await session.scalars(select(NewsItem).where(NewsItem.url == "https://example.com/item-tech-1"))).one()
    assert item.category == "technology"


def test_categorizer_english_keywords():
    assert infer_category("Military troops report frontline missile strikes in the east") == "war"
    assert infer_category("White House summit: President meets minister to discuss sanctions") == "politics"
    assert infer_category("Central bank warns of inflation risks on the stock market") == "economy"
    assert infer_category("New gadget software launch includes cyber security update") == "technology"
    assert infer_category("NASA telescope scientists make physics discovery in galaxy") == "science"
    assert infer_category("Hollywood celebrity pop star attends movie premiere") == "showbiz"
    assert infer_category("Hospital workers protest health policy after earthquake") == "society"


def test_categorizer_finance():
    # Економічна правда section tags: "Фінанси" is finance, business sections stay economy.
    assert infer_category("Курс валют на 1 грудня", tags=["Фінанси"]) == "finance"
    assert infer_category("Ford закриває завод", tags=["Бізнес"]) == "economy"
    assert infer_category("x", tags=["Новини компаній"]) == "economy"
    assert infer_category("x", tags=["Stock markets"]) == "finance"
    # Keywords: markets, banks, currency and investing are finance; macro stays economy.
    assert infer_category("Курс долара в обмінниках зріс") == "finance"
    assert infer_category("Ощадбанк підвищив ставки за депозитами") == "finance"
    assert infer_category("Bitcoin falls as Wall Street stocks slide") == "finance"
    assert infer_category("Уряд ухвалив бюджет: дефіцит і податки зростуть") == "economy"
    # Substrings that must not count as finance.
    assert infer_category("Від павербанків до зарядних станцій") is None
    assert infer_category("Stockholm hosts a jazz night") is None


async def test_ingest_routes_epravda_sections(session, monkeypatch):
    from sqlalchemy import select

    from db.models import NewsItem
    from services.fetcher import rss_client

    ep = next(f for f in rss_client.DEFAULT_FEEDS if f.name == "Економічна правда")
    assert ep.default_category is None
    ep_rss = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>EP</title>
<item><title>Курс валют: євро впав нижче 49 гривень</title>
<link>https://epravda.com.ua/finances/kurs-1/</link><category>Фінанси</category>
<pubDate>Tue, 01 Dec 2026 16:00:00 +0200</pubDate></item>
<item><title>Ford більше не вироблятиме автомобілі в Німеччині</title>
<link>https://epravda.com.ua/biznes/ford-2/</link><category>Бізнес</category>
<pubDate>Tue, 01 Dec 2026 16:10:00 +0200</pubDate></item>
</channel></rss>""".encode("utf-8")

    async def fake_fetch_all(http, sources):
        return parse_feed_bytes(ep_rss, ep)

    async def fake_summary(http, url, snippet):
        return ""

    monkeypatch.setattr(rss_client, "fetch_all_feeds", fake_fetch_all)
    monkeypatch.setattr(rss_client, "build_summary", fake_summary)

    class DummyHttp:
        async def close(self): ...

    assert await ingest_feeds(session, [ep], http=DummyHttp()) == 2
    categories = {n.url: n.category for n in (await session.scalars(select(NewsItem))).all()}
    assert categories == {
        "https://epravda.com.ua/finances/kurs-1/": "finance",
        "https://epravda.com.ua/biznes/ford-2/": "economy",
    }


async def test_ingest_feeds_assigns_world_scope(session, monkeypatch):
    from sqlalchemy import select
    from db.models import NewsItem
    from services.fetcher import rss_client

    world_src = FeedSource("BBC World", "https://example.com/world", scope="world")
    world_rss = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>T</title>
<item><title>World Leaders Meet at Summit</title>
<link>https://example.com/world-item-1</link>
<description>World news description</description>
<pubDate>Thu, 22 Oct 2026 13:00:00 +0300</pubDate></item>
</channel></rss>""".encode("utf-8")

    async def fake_fetch_all(http, sources):
        return parse_feed_bytes(world_rss, world_src)

    async def fake_summary(http, url, snippet):
        return "Summary text"

    monkeypatch.setattr(rss_client, "fetch_all_feeds", fake_fetch_all)
    monkeypatch.setattr(rss_client, "build_summary", fake_summary)

    class DummyHttp:
        async def close(self): ...

    assert await ingest_feeds(session, [world_src], http=DummyHttp()) == 1
    item = (await session.scalars(select(NewsItem).where(NewsItem.url == "https://example.com/world-item-1"))).one()
    assert item.scope == "world"


async def test_ingest_feeds_assigns_specialized_categories(session, monkeypatch):
    from sqlalchemy import select
    from db.models import NewsItem
    from services.fetcher import rss_client

    feeds = [
        FeedSource("Економічна правда", "https://example.com/ep", default_category="economy", scope="ua"),
        FeedSource("Наука.ua", "https://example.com/nauka", default_category="science", scope="ua"),
        FeedSource("Читомо", "https://example.com/chytomo", default_category="culture", scope="ua"),
        FeedSource("ТаблоID", "https://example.com/tabloid", default_category="showbiz", scope="ua"),
    ]

    def make_rss(name):
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>{name}</title>
<item><title>Title for {name}</title>
<link>https://example.com/{name}</link>
<description>Desc</description>
<pubDate>Thu, 22 Oct 2026 13:00:00 +0300</pubDate></item>
</channel></rss>""".encode("utf-8")

    async def fake_fetch_all(http, sources):
        entries = []
        for s in sources:
            entries.extend(parse_feed_bytes(make_rss(s.name), s))
        return entries

    async def fake_summary(http, url, snippet):
        return "Summary"

    monkeypatch.setattr(rss_client, "fetch_all_feeds", fake_fetch_all)
    monkeypatch.setattr(rss_client, "build_summary", fake_summary)

    class DummyHttp:
        async def close(self): ...

    assert await ingest_feeds(session, feeds, http=DummyHttp()) == 4
    for f in feeds:
        item = (await session.scalars(select(NewsItem).where(NewsItem.url == f"https://example.com/{f.name}"))).one()
        assert item.category == f.default_category
        assert item.scope == f.scope


async def test_ingest_feeds_skips_deep_extraction_for_old_entries(session, monkeypatch):
    from datetime import timedelta
    from db.models import utcnow
    from services.fetcher import rss_client
    from services.fetcher.rss_client import RawEntry

    now = utcnow()
    recent_entry = RawEntry(
        url="https://example.com/recent",
        title="Recent News",
        source="Test",
        published_at=now - timedelta(hours=1),
        snippet_html="Recent snippet",
        tags=[],
    )
    old_entry = RawEntry(
        url="https://example.com/old",
        title="Old News",
        source="Test",
        published_at=now - timedelta(days=5),
        snippet_html="Old snippet",
        tags=[],
    )

    deep_called_urls = []

    async def fake_fetch_all(http, sources):
        return [recent_entry, old_entry]

    async def fake_build_summary(http, url, snippet):
        deep_called_urls.append(url)
        return "Deep summary"

    monkeypatch.setattr(rss_client, "fetch_all_feeds", fake_fetch_all)
    monkeypatch.setattr(rss_client, "build_summary", fake_build_summary)

    class DummyHttp:
        async def close(self): ...

    inserted = await ingest_feeds(session, [SRC], http=DummyHttp())
    assert inserted == 2
    assert deep_called_urls == ["https://example.com/recent"]



# --- Feed HTTP behaviour (honest UA, retries, conditional GET) against a local aiohttp server ---

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

CHROME_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"


@pytest.fixture
async def feed_http(monkeypatch):
    """Start a local feed server driven by a list of (status, headers) responses; records request headers."""
    from services.fetcher import rss_client

    monkeypatch.setattr(rss_client, "_feed_validators", {})
    monkeypatch.setattr(rss_client, "FEED_RETRY_BASE_DELAY", 0)
    servers: list[TestServer] = []

    async def start(responses: list[tuple[int, dict[str, str]]]):
        seen: list[dict[str, str]] = []

        async def handler(request: web.Request) -> web.Response:
            seen.append(dict(request.headers))
            status, headers = responses[min(len(seen), len(responses)) - 1]
            body = RSS if status == 200 else b"Forbidden" if status == 403 else b""
            return web.Response(status=status, body=body if status != 304 else None, headers=headers)

        app = web.Application()
        app.router.add_get("/rss", handler)
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        return FeedSource("Local", str(server.make_url("/rss"))), seen

    yield start
    for server in servers:
        await server.close()


async def test_fetch_feed_identifies_as_rss_reader_not_browser(feed_http):
    from services.fetcher.rss_client import USER_AGENT, fetch_feed

    source, seen = await feed_http([(200, {})])
    # Even on a caller-supplied session with another UA, feeds go out with the bot's own identity.
    async with aiohttp.ClientSession(headers={"User-Agent": CHROME_UA}) as http:
        entries = await fetch_feed(http, source)

    assert len(entries) == 1
    assert seen[0]["User-Agent"] == USER_AGENT
    assert "Chrome" not in seen[0]["User-Agent"] and "aiohttp" not in seen[0]["User-Agent"]
    assert "application/rss+xml" in seen[0]["Accept"]


async def test_fetch_feed_retries_intermittent_403(feed_http):
    from services.fetcher.rss_client import fetch_feed

    source, seen = await feed_http([(403, {"Server": "cloudflare"}), (200, {})])
    async with aiohttp.ClientSession() as http:
        entries = await fetch_feed(http, source)

    assert len(seen) == 2
    assert len(entries) == 1


async def test_fetch_feed_gives_up_with_short_error(feed_http):
    from services.fetcher.rss_client import FEED_MAX_ATTEMPTS, FeedHTTPError, fetch_feed

    source, seen = await feed_http([(403, {"Server": "cloudflare"})])
    async with aiohttp.ClientSession() as http:
        with pytest.raises(FeedHTTPError) as exc_info:
            await fetch_feed(http, source)

    assert len(seen) == FEED_MAX_ATTEMPTS
    assert exc_info.value.status == 403
    assert str(exc_info.value).startswith("HTTP 403 from 127.0.0.1")
    assert "cloudflare" in str(exc_info.value)


async def test_fetch_feed_does_not_retry_404(feed_http):
    from services.fetcher.rss_client import FeedHTTPError, fetch_feed

    source, seen = await feed_http([(404, {})])
    async with aiohttp.ClientSession() as http:
        with pytest.raises(FeedHTTPError):
            await fetch_feed(http, source)
    assert len(seen) == 1


async def test_fetch_feed_uses_conditional_get(feed_http):
    from services.fetcher.rss_client import fetch_feed

    validators = {"ETag": 'W/"v1"', "Last-Modified": "Tue, 01 Dec 2026 12:00:00 GMT"}
    source, seen = await feed_http([(200, validators), (304, {})])
    async with aiohttp.ClientSession() as http:
        first = await fetch_feed(http, source)
        second = await fetch_feed(http, source)

    assert "If-None-Match" not in seen[0]
    assert seen[1]["If-None-Match"] == 'W/"v1"'
    assert seen[1]["If-Modified-Since"] == "Tue, 01 Dec 2026 12:00:00 GMT"
    assert len(first) == 1
    assert second == []


async def test_resolver_prefers_ipv6(monkeypatch):
    import socket
    from aiohttp.resolver import ThreadedResolver
    from services.fetcher.http_client import PreferIPv6Resolver

    def result(family, host):
        return {"hostname": "h", "host": host, "port": 443, "family": family, "proto": 0, "flags": 0}

    async def fake_resolve(self, host, port=0, family=socket.AF_INET):
        return [result(socket.AF_INET, "1.1.1.1"), result(socket.AF_INET6, "::1"), result(socket.AF_INET, "2.2.2.2")]

    monkeypatch.setattr(ThreadedResolver, "resolve", fake_resolve)
    hosts = [r["host"] for r in await PreferIPv6Resolver().resolve("h", 443, socket.AF_UNSPEC)]
    assert hosts == ["::1", "1.1.1.1", "2.2.2.2"]


async def test_http_session_uses_bot_ua_and_ipv6_first_resolver():
    from services.fetcher.http_client import USER_AGENT, PreferIPv6Resolver, create_http_session

    session = create_http_session()
    try:
        assert session.headers["User-Agent"] == USER_AGENT
        assert "Mozilla" not in USER_AGENT and "aiohttp" not in USER_AGENT
        assert isinstance(session.connector._resolver, PreferIPv6Resolver)
        assert session.connector.use_dns_cache is False
    finally:
        await session.close()
