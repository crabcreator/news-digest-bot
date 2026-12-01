import asyncio
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from google.genai import errors as genai_errors

from core.categories import ALL_CATEGORY_KEYS
from db import crud
from db.models import NewsItem, utcnow
from services.summarizer.digest_service import get_or_generate_digest
from services.summarizer.formatter import DIVIDER, FOOTER, render_digest, render_empty_digest, split_message
from services.summarizer.gemini_client import GeminiSummarizer, SummarizationError, Topic
from services.summarizer.prompts import format_item

ALL = list(ALL_CATEGORY_KEYS)
D = date(2026, 10, 22)


def item(id_, category="war", url=None, source="Суспільне", title="Заголовок", summary="Текст"):
    return NewsItem(id=id_, url=url or f"https://example.com/{id_}", url_hash=str(id_), title=title,
                    source=source, category=category, summary=summary, published_at=utcnow())


# ------------------------------------------------------------------ formatter


def test_render_matches_template_and_escapes():
    items = [item(1, source="A&B", url='https://e.com/a?x=1&y="2"'), item(2, "economy")]
    topics = [
        Topic(category="war", headline="Удар <script>", summary="Перше. Друге.", source_id=1),
        Topic(category="economy", headline="Курс", summary="НБУ тримає курс.", source_id=2),
    ]
    text = render_digest(topics, items, ALL, D)
    assert text.startswith("📰 <b>Головне за день</b> | 22.10.2026\n⏱ Час читання: ~1 хв")
    assert "🪖 <b>Війна та фронт</b>\n• <b>Удар &lt;script&gt;</b>\nПерше. Друге." in text
    assert '🔗 Джерело: <a href="https://e.com/a?x=1&amp;y=&quot;2&quot;">A&amp;B</a>' in text
    assert text.index("Війна") < text.index("Економіка")  # canonical category order
    assert text.endswith(f"{DIVIDER}\n\n{FOOTER}")
    assert "<script>" not in text


def test_render_drops_invalid_topics():
    items = [item(1, "war"), item(2, "culture")]
    topics = [
        Topic(category="war", headline="Ok", summary="s", source_id=1),
        Topic(category="war", headline="Dup source", summary="s", source_id=1),
        Topic(category="war", headline="Hallucinated", summary="s", source_id=999),
        Topic(category="culture", headline="Not allowed", summary="s", source_id=2),
        Topic(category="bogus", headline="Fallback to item category", summary="s", source_id=2),
    ]
    text = render_digest(topics, items, ["war"], D)
    assert "Ok" in text and "Dup source" not in text and "Hallucinated" not in text
    assert "Not allowed" not in text and "Fallback" not in text
    assert render_digest([], items, ALL, D) is None


def test_render_trims_to_budget():
    items = [item(i, "war") for i in range(1, 8)]
    topics = [Topic(category="war", headline=f"H{i}", summary="слово " * 100, source_id=i) for i in range(1, 8)]
    text = render_digest(topics, items, ALL, D, max_chars=3800)
    assert len(text) <= 3800 and "H1" in text and "H7" not in text


def test_empty_digest_notice():
    text = render_empty_digest(D, "за добу")
    assert "за добу" in text and FOOTER in text and "<a" not in text


def test_split_message_at_dividers_and_tag_safe():
    sections = [f"🪖 <b>Cat{i}</b>\n• <b>H</b>\n" + ("слово " * 150) for i in range(6)]
    text = f"\n\n{DIVIDER}\n\n".join(sections)
    chunks = split_message(text, limit=1500)
    assert len(chunks) > 1 and all(len(c) <= 1500 for c in chunks)
    for c in chunks:
        assert c.count("<b>") == c.count("</b>")
    assert split_message("short") == ["short"]


def test_split_message_handles_oversized_line():
    chunks = split_message("слово " * 1000, limit=500)
    assert all(len(c) <= 500 for c in chunks) and len(chunks) > 1


def test_prompt_item_format():
    line = format_item(item(7, None, title="T", summary="x " * 300))
    assert line.startswith("[7 | Суспільне | ? | T | ") and len(line) < 300


# ------------------------------------------------------------------ gemini client


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    async def generate_content(self, **kwargs):
        self.calls += 1
        self.requests = getattr(self, "requests", []) + [kwargs]
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return SimpleNamespace(text=outcome)


def make_summarizer(outcomes, **kwargs):
    models = FakeModels(outcomes)
    client = SimpleNamespace(aio=SimpleNamespace(models=models))
    kwargs = {"backoff_base_seconds": 0, "max_attempts": 3, "timeout_seconds": 5, **kwargs}
    return GeminiSummarizer("k", client=client, **kwargs), models


GOOD = json.dumps({"topics": [{"category": "war", "headline": "H", "summary": "S", "source_id": 1}]})


def test_gemini_strips_markdown_fences():
    fenced = f"```json\n{GOOD}\n```"
    topics = GeminiSummarizer._parse(fenced)
    assert len(topics) == 1 and topics[0].headline == "H"


async def test_gemini_retries_transient_errors():
    s, models = make_summarizer([genai_errors.ServerError(503, {"error": {"message": "overloaded"}}), "not json", GOOD])
    topics = await s.generate_topics([item(1)], ALL, 24)
    assert models.calls == 3 and topics[0].source_id == 1


async def test_gemini_gives_up_after_max_attempts():
    err = genai_errors.ClientError(429, {"error": {"message": "quota"}})
    s, models = make_summarizer([err, err, err])
    with pytest.raises(SummarizationError):
        await s.generate_topics([item(1)], ALL, 24)
    assert models.calls == 3


async def test_gemini_does_not_retry_client_errors():
    s, models = make_summarizer([genai_errors.ClientError(400, {"error": {"message": "bad"}})], fallback_model=None)
    with pytest.raises(SummarizationError):
        await s.generate_topics([item(1)], ALL, 24)
    assert models.calls == 1


async def test_gemini_drops_a_model_with_client_error_and_retries_the_other(caplog):
    # Production 2026-12-01: primary timed out (504), the fallback model answered 404, and the
    # request gave up silently. Now the 404 is logged and the primary gets another attempt.
    s, models = make_summarizer([
        genai_errors.ServerError(504, {"error": {"message": "Deadline expired"}}),
        genai_errors.ClientError(404, {"error": {"message": "model not found"}}),
        GOOD,
    ])
    with caplog.at_level("WARNING"):
        assert len(await s.generate_topics([item(1)], ALL, 24)) == 1
    assert [r["model"] for r in models.requests] == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    assert "failed permanently: 404 model not found" in caplog.text


async def test_gemini_thinking_level_is_sent_and_dropped_after_400():
    s, models = make_summarizer(
        [genai_errors.ClientError(400, {"error": {"message": "thinking_level not supported"}}), GOOD],
        thinking_level="low",
        fallback_model=None,
    )
    assert len(await s.generate_topics([item(1)], ALL, 24)) == 1
    first, second = (r["config"].thinking_config for r in models.requests)
    assert first.thinking_level == "LOW" and second is None


async def test_gemini_timeout_is_retried():
    s, models = make_summarizer([asyncio.TimeoutError(), GOOD])
    assert len(await s.generate_topics([item(1)], ALL, 24)) == 1


async def test_gemini_skips_call_without_items():
    s, models = make_summarizer([])
    assert await s.generate_topics([], ALL, 24) == []
    assert models.calls == 0


# ------------------------------------------------------------------ digest service


class FakeSummarizer:
    def __init__(self):
        self.calls = 0

    async def generate_topics(self, items, categories, window_hours):
        self.calls += 1
        return [Topic(category="war", headline="H", summary="S", source_id=items[0].id)]


async def seed(session, hours_ago=1):
    now = utcnow()
    await crud.add_news_items(session, [crud.NewsItemData("https://e.com/1", "T", "Src", now - timedelta(hours=hours_ago), "war", "x")])


async def test_service_generates_then_serves_cache(session):
    await seed(session)
    fake = FakeSummarizer()
    r1 = await get_or_generate_digest(session, fake, ALL, "daily")
    r2 = await get_or_generate_digest(session, fake, ALL, "daily")
    assert fake.calls == 1 and not r1.from_cache and r2.from_cache
    assert r1.digest_id == r2.digest_id and "🔗" in r1.text


async def test_service_now_uses_short_window_and_separate_cache(session):
    await seed(session, hours_ago=10)
    fake = FakeSummarizer()
    now_result = await get_or_generate_digest(session, fake, ALL, "now")
    assert fake.calls == 0 and now_result.digest_id is None and "<a" not in now_result.text  # nothing in last 4h
    daily = await get_or_generate_digest(session, fake, ALL, "daily")
    assert daily.digest_id is not None and fake.calls == 1


async def test_service_separate_cache_per_category_group(session):
    await seed(session)
    fake = FakeSummarizer()
    await get_or_generate_digest(session, fake, ALL, "daily")
    await get_or_generate_digest(session, fake, ["war", "politics"], "daily")
    assert fake.calls == 2


async def test_service_expired_cache_regenerates(session):
    await seed(session)
    fake = FakeSummarizer()
    await get_or_generate_digest(session, fake, ALL, "daily")
    later = utcnow() + timedelta(minutes=61)
    r = await get_or_generate_digest(session, fake, ALL, "daily", now_utc=later)
    # news is 1h old at seed time, still inside the 24h window at +61min
    assert fake.calls == 2 and not r.from_cache


async def test_service_loads_only_newest_context_items(session):
    from services.summarizer.prompts import MAX_CONTEXT_ITEMS

    now = utcnow()
    await crud.add_news_items(
        session,
        [
            crud.NewsItemData(f"https://e.com/{i}", f"T{i}", "Src", now - timedelta(minutes=i + 1), "war", "x")
            for i in range(MAX_CONTEXT_ITEMS + 30)
        ],
    )
    seen: list = []

    class Capturing(FakeSummarizer):
        async def generate_topics(self, items, categories, window_hours):
            seen.extend(items)
            return await super().generate_topics(items, categories, window_hours)

    await get_or_generate_digest(session, Capturing(), ALL, "daily")
    assert len(seen) == MAX_CONTEXT_ITEMS
    assert seen[0].title == "T0"  # newest first


async def test_service_no_categories_returns_notice(session):
    fake = FakeSummarizer()
    r = await get_or_generate_digest(session, fake, [], "daily")
    assert r.digest_id is None and fake.calls == 0


async def test_gemini_rotates_to_fallback_model_on_overload():
    used = []

    class RecordingModels(FakeModels):
        async def generate_content(self, **kwargs):
            used.append(kwargs["model"])
            return await super().generate_content(**kwargs)

    overloaded = genai_errors.ServerError(503, {"error": {"message": "high demand"}})
    models = RecordingModels([overloaded, GOOD])
    client = SimpleNamespace(aio=SimpleNamespace(models=models))
    s = GeminiSummarizer("k", model="primary", fallback_model="backup", client=client, backoff_base_seconds=0)
    assert len(await s.generate_topics([item(1)], ALL, 24)) == 1
    assert used == ["primary", "backup"]


def test_render_keeps_apostrophes_readable():
    topics = [Topic(category="war", headline="Прем'єр", summary="Дев'ять днів", source_id=1)]
    text = render_digest(topics, [item(1)], ALL, D)
    assert "Прем'єр" in text and "&#x27;" not in text


def test_render_and_prompt_include_finance():
    from services.summarizer.prompts import build_user_prompt

    items = [item(1, "economy"), item(2, "finance", source="Yahoo Finance"), item(3, "technology")]
    topics = [
        Topic(category="technology", headline="Чипи", summary="s", source_id=3),
        Topic(category="finance", headline="S&P 500", summary="s", source_id=2),
        Topic(category="economy", headline="Бюджет", summary="s", source_id=1),
    ]
    text = render_digest(topics, items, ALL, D)
    assert "📈 <b>Фінанси</b>\n• <b>S&amp;P 500</b>" in text
    assert text.index("Економіка") < text.index("Фінанси") < text.index("Технології")
    assert "finance (Фінанси)" in build_user_prompt(items, ["economy", "finance"], 24)


def test_empty_fallback_model_env_means_none(monkeypatch):
    from core.config import Settings

    s_default = Settings(bot_token="1:T", gemini_api_key="k", _env_file=None)
    assert s_default.gemini_fallback_model == "gemini-3.1-flash-lite"
    assert s_default.gemini_timeout_seconds == 60  # also Google's server-side deadline
    assert s_default.gemini_thinking_level == "low"
    monkeypatch.setenv("GEMINI_THINKING_LEVEL", "")
    assert Settings(bot_token="1:T", gemini_api_key="k", _env_file=None).gemini_thinking_level is None

    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "")
    s = Settings(bot_token="1:T", gemini_api_key="k", _env_file=None)
    assert s.gemini_fallback_model is None


# ------------------------------------------------------------------ extractive fallback


def test_fallback_topics_are_diverse_and_deduplicated():
    from services.summarizer.fallback import build_fallback_topics

    items = [
        item(1, "war", title="Росія атакувала Київ ракетами вночі", summary="Деталі атаки."),
        item(2, "war", title="Росія атакувала Київ ракетами цієї ночі", summary="Інші деталі."),  # near-duplicate
        item(3, "war", title="ЗСУ звільнили село на Харківщині", summary="Село звільнено."),
        item(4, "war", title="Третя воєнна новина про щось інше", summary="Ще."),
        item(5, "economy", title="НБУ залишив облікову ставку", summary="Ставка 15%."),
        item(6, None, title="Без категорії"),
    ]
    topics = build_fallback_topics(items, ALL)
    ids = [t.source_id for t in topics]
    assert 2 not in ids and 6 not in ids  # duplicate and uncategorised skipped
    assert ids.count(4) == 0  # max 2 per category
    assert {1, 3, 5} == set(ids)
    assert all(t.summary for t in topics)


def test_fallback_respects_category_filter_and_renders_notice():
    from services.summarizer.fallback import FALLBACK_NOTICE, build_fallback_topics

    items = [item(1, "war", title="Новина війни"), item(2, "culture", title="Новина культури")]
    topics = build_fallback_topics(items, ["culture"])
    assert [t.source_id for t in topics] == [2]
    text = render_digest(topics, items, ["culture"], D, notice=FALLBACK_NOTICE)
    assert "⚠️ ШІ-підсумок" in text and "Новина культури" in text and "Новина війни" not in text


async def test_service_serves_fallback_when_gemini_fails_and_does_not_cache(session):
    await seed(session)

    class Failing:
        calls = 0

        async def generate_topics(self, *a):
            Failing.calls += 1
            raise SummarizationError("503")

    r1 = await get_or_generate_digest(session, Failing(), ALL, "now")
    r2 = await get_or_generate_digest(session, Failing(), ALL, "now")
    assert "ШІ-підсумок тимчасово недоступний" in r1.text and r1.digest_id is None
    assert Failing.calls == 2  # not cached: every request retries Gemini


async def test_service_raises_when_fallback_has_nothing(session):
    await crud.add_news_items(
        session, [crud.NewsItemData("https://e.com/u", "T", "Src", utcnow() - timedelta(hours=1), None, "x")]
    )

    class Failing:
        async def generate_topics(self, *a):
            raise SummarizationError("503")

    with pytest.raises(SummarizationError):
        await get_or_generate_digest(session, Failing(), ALL, "now")


def test_build_user_prompt_with_tech_subcategories():
    from services.summarizer.prompts import build_user_prompt

    items = [item(1, "technology", title="OpenAI реліз", summary="Нова модель")]

    # All subcategories -> no restriction
    prompt_all = build_user_prompt(items, ["technology"], 24, tech_subcategories=None)
    assert 'For the "technology" category, only include events' not in prompt_all

    # Subset of subcategories -> restriction added
    prompt_sub = build_user_prompt(items, ["technology"], 24, tech_subcategories=["ai", "cybersec"])
    assert 'For the "technology" category, only include events from these specific fields: ai (Штучний інтелект (AI)), cybersec (Кібербезпека)' in prompt_sub


def test_cache_key_with_tech_subcategories():
    from services.summarizer.digest_service import cache_key

    # all categories and default tech subcategories -> standard key
    k1 = cache_key(ALL, "daily", tech_subcategories=None)
    assert k1 == "all"
    assert "[tech:" not in k1

    # subset of tech subcategories -> suffixed key
    k2 = cache_key(ALL, "daily", tech_subcategories=["ai", "cybersec"])
    assert k2 == "all[tech:ai,cybersec]"


def test_divider_uses_em_dashes():
    assert DIVIDER == "———————————————"
    assert all(ch == "—" for ch in DIVIDER)


def test_system_instruction_topic_limits_and_balancing():
    from services.summarizer.prompts import MAX_TOPICS, MIN_TOPICS, SYSTEM_INSTRUCTION
    from services.summarizer.formatter import resolve_topics

    assert MAX_TOPICS == 8 and MIN_TOPICS == 5
    assert "5-8 most significant events" in SYSTEM_INSTRUCTION
    assert "strive to include at least 1 event from each allowed category" in SYSTEM_INSTRUCTION

    # resolve_topics respects new MAX_TOPICS = 8
    items = [item(i, "war") for i in range(1, 11)]
    topics = [Topic(category="war", headline=f"H{i}", summary=f"S{i}", source_id=i) for i in range(1, 11)]
    resolved = resolve_topics(topics, {i.id: i for i in items}, ["war"])
    assert len(resolved) == 8


def test_world_news_cache_key_and_headers():
    from datetime import date
    from services.summarizer.digest_service import cache_key
    from services.summarizer.formatter import _header, render_empty_digest
    from services.summarizer.prompts import build_user_prompt

    k_ua = cache_key(ALL, "daily", scope="ua")
    assert k_ua == "all"

    k_world = cache_key(ALL, "daily", scope="world")
    assert k_world == "world:all"

    k_world_now = cache_key(ALL, "now", scope="world")
    assert k_world_now == "world:now:all"

    hdr_ua = _header(date(2026, 10, 24), scope="ua")
    assert "📰 <b>Головне за день</b>" in hdr_ua

    hdr_world = _header(date(2026, 10, 24), scope="world")
    assert "🌍 <b>Світові новини</b>" in hdr_world

    empty_world = render_empty_digest(date(2026, 10, 24), scope="world")
    assert "🌍 <b>Світові новини</b>" in empty_world
    assert "у світі" in empty_world

    prompt_world = build_user_prompt([item(1, "war")], ["war"], 24, scope="world")
    assert "WORLD NEWS" in prompt_world


# ------------------------------------------------------------------ UA / world deduplication


def test_extract_headlines_reads_rendered_and_escaped_digest():
    from services.summarizer.formatter import extract_headlines

    items = [item(1), item(2, "economy")]
    topics = [
        Topic(category="war", headline="Удар <по> Києву & області", summary="С.", source_id=1),
        Topic(category="economy", headline="НБУ зберіг ставку", summary="С.", source_id=2),
    ]
    text = render_digest(topics, items, ALL, D)
    assert extract_headlines(text) == ["Удар <по> Києву & області", "НБУ зберіг ставку"]
    assert extract_headlines(render_empty_digest(D)) == []


def test_prompt_lists_covered_events_only_when_given():
    from services.summarizer.prompts import build_user_prompt

    plain = build_user_prompt([item(1)], ["war"], 24, scope="world")
    assert "already received" not in plain
    prompt = build_user_prompt([item(1)], ["war"], 24, scope="world", exclude_headlines=["Удар по Києву"])
    assert "Do NOT select them again" in prompt and "- Удар по Києву" in prompt
    assert prompt.index("Удар по Києву") < prompt.index("News items:")


def test_drop_repeated_topics_is_strict():
    from services.summarizer.digest_service import drop_repeated_topics

    covered = ["Росія вночі атакувала Київ балістичними ракетами"]
    repeat = Topic(category="war", headline="Росія атакувала Київ балістичними ракетами вночі", summary="С", source_id=1)
    related = Topic(category="war", headline="Росія атакувала енергетику Одещини дронами", summary="С", source_id=2)
    other = Topic(category="economy", headline="ЄС затвердив новий пакет допомоги", summary="С", source_id=3)
    assert drop_repeated_topics([repeat, related, other], covered) == [related, other]
    assert drop_repeated_topics([repeat], []) == [repeat]


class WorldSummarizer:
    """Returns the same event the Ukrainian digest already had, plus a different one."""

    def __init__(self):
        self.calls: list[dict] = []

    async def generate_topics(self, items, categories, window_hours, **kwargs):
        self.calls.append(kwargs)
        return [
            Topic(category="war", headline="Росія вночі атакувала Київ балістичними ракетами", summary="С", source_id=items[0].id),
            Topic(category="war", headline="Саміт НАТО погодив новий оборонний план", summary="С", source_id=items[1].id),
        ]


async def seed_world(session):
    now = utcnow()
    await crud.add_news_items(
        session,
        [
            crud.NewsItemData(f"https://w.com/{i}", f"W{i}", "BBC World", now - timedelta(hours=1), "war", "x", scope="world")
            for i in range(2)
        ],
    )


async def test_world_digest_skips_events_from_ukrainian_digest(session):
    await seed_world(session)
    fake = WorldSummarizer()
    covered = ("Росія атакувала Київ балістичними ракетами вночі",)
    r = await get_or_generate_digest(session, fake, ALL, "daily", scope="world", exclude_headlines=covered)
    assert fake.calls[0]["exclude_headlines"] == covered  # the model is told what to skip...
    assert "НАТО" in r.text and "Київ" not in r.text  # ...and a repeat that slips through is dropped
    assert r.headlines == ("Саміт НАТО погодив новий оборонний план",)


async def test_world_digest_cache_is_keyed_by_exclusions(session):
    await seed_world(session)
    fake = WorldSummarizer()
    a = await get_or_generate_digest(session, fake, ALL, "daily", scope="world", exclude_headlines=("Подія А",))
    b = await get_or_generate_digest(session, fake, ALL, "daily", scope="world", exclude_headlines=("Подія А",))
    c = await get_or_generate_digest(session, fake, ALL, "daily", scope="world", exclude_headlines=("Подія Б",))
    assert b.from_cache and b.digest_id == a.digest_id  # same exclusions share one generation
    assert not c.from_cache and len(fake.calls) == 2  # different exclusions never reuse it
