import pytest
from pydantic import ValidationError

from core.config import Settings


def test_settings_load(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    s = Settings(_env_file=None)
    assert s.default_delivery_hour == 21
    assert s.database_url.startswith("sqlite+aiosqlite")
    assert len(s.rss_feeds) == 24
    # Економічна правда has no default category: its section tags route items to finance or economy.
    assert any(f.name == "Економічна правда" and f.default_category is None and f.scope == "ua" for f in s.rss_feeds)
    assert any(f.name == "Yahoo Finance" and f.default_category == "finance" and f.scope == "world" for f in s.rss_feeds)
    assert any(f.name == "Наука.ua" and f.default_category == "science" and f.scope == "ua" for f in s.rss_feeds)
    assert any(f.name == "Читомо" and f.default_category == "culture" and f.scope == "ua" for f in s.rss_feeds)
    assert any(f.name == "ТаблоID" and f.default_category == "showbiz" and f.scope == "ua" for f in s.rss_feeds)
    assert any(f.name == "CNBC Economy" and f.default_category == "economy" and f.scope == "world" for f in s.rss_feeds)
    assert any(f.name == "Nature News" and f.default_category == "science" and f.scope == "world" for f in s.rss_feeds)
    assert any(f.name == "BBC Culture" and f.default_category == "culture" and f.scope == "world" for f in s.rss_feeds)
    assert any(f.name == "Variety" and f.default_category == "showbiz" and f.scope == "world" for f in s.rss_feeds)


def test_custom_rss_feeds(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv(
        "RSS_FEEDS",
        '[{"name": "Custom Tech", "url": "https://example.com/rss", "default_category": "technology"}]',
    )
    s = Settings(_env_file=None)
    assert len(s.rss_feeds) == 1
    assert s.rss_feeds[0].name == "Custom Tech"
    assert s.rss_feeds[0].url == "https://example.com/rss"
    assert s.rss_feeds[0].default_category == "technology"


def test_admin_ids_parsing(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("GEMINI_API_KEY", "k")

    # Default empty
    s = Settings(_env_file=None)
    assert s.admin_ids == []

    # Comma-separated
    monkeypatch.setenv("ADMIN_IDS", " 111, 222 , 333 ")
    s = Settings(_env_file=None)
    assert s.admin_ids == [111, 222, 333]

    # JSON list
    monkeypatch.setenv("ADMIN_IDS", "[444, 555]")
    s = Settings(_env_file=None)
    assert s.admin_ids == [444, 555]

    # Empty string
    monkeypatch.setenv("ADMIN_IDS", "  ")
    s = Settings(_env_file=None)
    assert s.admin_ids == []


def test_settings_require_secrets(monkeypatch):
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_default_feed_lists_are_in_sync(monkeypatch):
    """The feed list is duplicated in Settings and rss_client.DEFAULT_FEEDS; they must not drift apart."""
    from services.fetcher.rss_client import DEFAULT_FEEDS

    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    s = Settings(_env_file=None)
    assert [(f.name, f.url, f.default_category, f.scope) for f in s.rss_feeds] == [
        (f.name, f.url, f.default_category, f.scope) for f in DEFAULT_FEEDS
    ]
