"""Cheap rule-based category inference (RSS tags + Ukrainian keyword stems).

Items that cannot be classified here are left with `category=None` and are
classified later by Gemini in the summarization pipeline.
"""

import re
from collections.abc import Iterable

# Keyword stems, matched case-insensitively as substrings. Order matters only for ties.
_KEYWORDS: dict[str, tuple[str, ...]] = {
    "war": (
        "фронт", "обстріл", "ракет", "дрон", "шахед", "безпілот", "атак", "зсу", "збройн", "окуп",
        "військов", "бойов", "наступ", "повітряні сили", "тривог", "генштаб", "оборон", "полон",
        "артилері", "танк", "загибл", "евакуац", "мобілізац", "перемир", "бойові дії",
        " war ", "frontline", "missile", "military", "troops", "ceasefire", "air strike", "artillery",
    ),
    "politics": (
        "президент", "зеленськ", "верховна рада", "рада ухвалила", "уряд", "міністр", "депутат", "вибор",
        "санкці", "нато", "єс ", "євросоюз", "дипломат", "переговор", "саміт", "закон", "прем'єр",
        "кабмін", "партія", "трамп", "путін", "посол", "кремл",
        "president", "minister", "parliament", "election", "government", "senate", "congress", "summit",
        "diplomat", "sanction", "white house",
    ),
    # Economy is the macro picture (prices, budget, trade, monetary policy); finance is markets,
    # banks, currencies and investing.
    "economy": (
        "економ", "інфляц", "нбу", "гривн", "бюджет", "податк", "ввп", "експорт",
        "імпорт", "ціни", "ціна", "тариф", "кредит", "борг", "мвф", "ринок",
        "зарплат", "пенсі",
        "econom", "inflation", "central bank", "gdp", "market", "trade tariff", "interest rate",
    ),
    "finance": (
        # " банк" (word start) so that "павербанк" doesn't match; named banks are listed explicitly.
        " банк", "приватбанк", "ощадбанк", "монобанк", "бірж", "валют", "курс долар", "курс євро", "обмінн",
        "інвестиц", "інвестор", "фондов", "облігац", "овдп", "депозит", "іпотек", "страхов", "дивіденд",
        "крипт", "біткоїн", "цінні папер", "цінних папер",
        " stocks", "stock market", "share price", "wall street", "nasdaq", "s&p", "dow jones",
        "investor", "investing", "bond yield", "crypto", "bitcoin", "dividend", "earnings", " ipo", "hedge fund",
        "banking", " lender", "forex", "currenc", "exchange rate", "equities",
    ),
    "technology": (
        "технолог", "штучний інтелект", " ші ", "chatgpt", "openai", "google", "apple", "microsoft", "смартфон",
        "кібер", "хакер", "програм", "стартап", "робот", "космос", "spacex", "iphone", "android",
        "інтернет", "нейромереж", "гаджет",
        "technolog", "software", "hardware", "cyber", "gadget", "semiconductor",
    ),
    "science": (
        "наук", "вчен", "досліджен", "відкритт", "астроном", "телескоп", "nasa", "наса",
        "фізик", "біолог", "археолог", "експедиц", "генет", "лаборатор", "планет", "галактик",
        "science", "scientist", "astronomy", "telescope", "physics", "biology", "space telescope",
    ),
    "culture": (
        "культур", "кіно", "фільм", "музик", "концерт", "театр", "виставк", "письменник", "книг", "фестивал",
        "оскар", "художник", "музей", "серіал", "літератур", "мистецтв",
        "culture", "cinema", "movie", "theatre", "museum", "literature", "festival", "oscar",
    ),
    "showbiz": (
        "шоу-бізнес", "зірк", "селебріті", "євробачен", "голлівуд", "знаменитост", "модел",
        "блогер", "інстаграм", "розлучен", "весілл", "чутк", "скандал", "шоубіз", "співак", "співачк",
        "showbiz", "celebrity", "hollywood", "pop star",
    ),
    "society": (
        "суспільств", "школ", "освіт", "лікар", "медицин", "здоров", "погода", "пожеж", "дтп", "поліці",
        "суд", "соціальн", "переселен", "біженц", "спорт", "футбол", "комунальн", "опалення",
        "освітлення", "вакцин", "екологі",
        "society", "hospital", "healthcare", "police", "protest", "climate change", "wildfire", "earthquake",
    ),
}

# Feed-provided section names mapped to our categories (rarely populated by Ukrainian feeds).
_TAG_MAP: dict[str, str] = {
    "політика": "politics",
    "війна": "war",
    "економіка": "economy",
    "технології": "technology",
    "наука": "science",
    "культура": "culture",
    "шоу-бізнес": "showbiz",
    "шоубіз": "showbiz",
    "суспільство": "society",
    "society": "society",
    "politics": "politics",
    "economy": "economy",
    "technology": "technology",
    "science": "science",
    "culture": "culture",
    "showbiz": "showbiz",
    # Section names of Економічна правда, which has no per-section feeds: its "Фінанси" section
    # becomes finance, the business/infrastructure sections stay economy.
    "фінанси": "finance",
    "бізнес": "economy",
    "новини компаній": "economy",
    "інфраструктура": "economy",
    "енергетика": "economy",
    # English section tags (e.g. The Guardian).
    "finance": "finance",
    "money": "finance",
    "markets": "finance",
    "stock markets": "finance",
    "banking": "finance",
    "cryptocurrencies": "finance",
    "business": "economy",
    "economics": "economy",
}

_WORD_SPLIT = re.compile(r"\s+")


def infer_category(title: str, summary: str | None = None, tags: Iterable[str] = ()) -> str | None:
    """Return a category key or None when the item is ambiguous."""
    for tag in tags:
        mapped = _TAG_MAP.get(tag.strip().lower())
        if mapped:
            return mapped

    text = f" {title} {summary or ''} ".lower()
    text = _WORD_SPLIT.sub(" ", text)
    scores: dict[str, int] = {}
    for category, stems in _KEYWORDS.items():
        hits = sum(1 for stem in stems if stem in text)
        # Title hits are a stronger signal than summary hits.
        hits += sum(1 for stem in stems if stem in f" {title.lower()} ")
        if hits:
            scores[category] = hits
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return None  # tie: let the LLM decide
    return ranked[0][0]
