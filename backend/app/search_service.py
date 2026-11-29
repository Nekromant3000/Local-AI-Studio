"""Мульти-поисковик DuckDuckGo (ddgs) / SearXNG / Brave / Tavily + контекст выдачи.

Единая точка входа ``web_search()`` нормализует результаты всех провайдеров к
виду ``{title, url, snippet}``. Страницы из топ-4 выдачи скачиваются существующим
URL-парсером (``url_context``: httpx + trafilatura + кэш ``data/url_cache/``), а
в контекст модели уходят только наиболее релевантные вопросу фрагменты
(~``MAX_SNIPPET_TOKENS`` токенов на источник) — чтобы поиск не раздувал окно.

Режимы (``searchMode``): ``auto`` — быстрый классификатор + LLM-проверка
необходимости поиска; ``always`` — 2–3 поисковых запроса перед каждым ответом;
``deep`` — адаптивный Deep Research: раунд широких запросов, затем уточнения по
найденному и, при противоречиях, третий раунд (бюджет контекста ~6-7k токенов).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from starlette.concurrency import run_in_threadpool

from .config import (
    DEFAULT_SEARCH_PROVIDER,
    SEARCH_DEEP_BUDGET_TOKENS,
    SEARCH_DEEP_ROUND1_QUERIES,
    SEARCH_DEEP_ROUNDS,
    SEARCH_DEEP_SHORT_SNIPPET_TOKENS,
    SEARCH_PROVIDERS,
    load_settings,
)
from .tokens import count_tokens
from .url_context import fetch_url_page, normalize_url

logger = logging.getLogger(__name__)

MAX_SEARCH_QUERIES = 3
MAX_RESULTS_PER_QUERY = 5
MAX_SOURCES = 4  # страниц скачивается и очищается
MAX_SNIPPET_TOKENS = 500  # релевантный фрагмент на источник
SEARCH_TIMEOUT = httpx.Timeout(15.0, connect=8.0)
CLASSIFY_TIMEOUT = httpx.Timeout(45.0, connect=8.0)


class SearchError(RuntimeError):
    """Понятная пользователю ошибка поиска (не валит генерацию — роутер её показывает)."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Провайдеры: все возвращают «сырые» словари, которые нормализует web_search
# ---------------------------------------------------------------------------

def _ddgs_search(query: str, max_results: int) -> list[dict[str, Any]]:
    """Бесплатный поиск DuckDuckGo (наследник duckduckgo_search), без ключей."""
    try:
        from ddgs import DDGS
    except ImportError as exc:  # pragma: no cover
        raise SearchError(
            "Библиотека ddgs не установлена: backend\\.venv\\Scripts\\python.exe -m pip install ddgs"
        ) from exc
    region = "ru-ru" if re.search(r"[а-яё]", query, re.IGNORECASE) else "wt-wt"
    last_error: Exception | None = None
    for attempt in range(2):  # движки ddgs нестабильны: одна мягкая ретрая
        try:
            with DDGS(timeout=20) as ddgs:
                return list(
                    ddgs.text(
                        query, region=region, safesearch="moderate", max_results=max_results
                    )
                )
        except Exception as exc:
            last_error = exc
            if attempt == 0:
                continue
        break
    raise SearchError(
        f"DuckDuckGo не ответил ({last_error.__class__.__name__}). "
        "Попробуйте позже или смените провайдера поиска."
    ) from last_error


async def _searxng_search(query: str, max_results: int, base_url: str) -> list[dict[str, Any]]:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise SearchError(
            "Провайдер SearXNG выбран, но адрес сервера не задан (настройка searxngUrl)"
        )
    if "://" not in base:
        base = f"http://{base}"
    try:
        async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT, follow_redirects=True) as client:
            response = await client.get(
                f"{base}/search", params={"q": query, "format": "json", "language": "all"}
            )
    except httpx.HTTPError as exc:
        raise SearchError(
            f"SearXNG недоступен по адресу {base}: {exc.__class__.__name__}"
        ) from exc
    if response.status_code == 403:
        raise SearchError(
            "SearXNG отклонил JSON-запрос (403): включите формат json в settings.yml "
            "(search.formats: [html, json])"
        )
    if response.status_code >= 400:
        raise SearchError(f"SearXNG вернул {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise SearchError(
            f"SearXNG ({base}) вернул не JSON — проверьте searxngUrl и formats: [json]"
        ) from exc
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise SearchError("В ответе SearXNG нет поля results")
    return results[:max_results]


async def _brave_search(query: str, max_results: int, api_key: str) -> list[dict[str, Any]]:
    if not api_key:
        raise SearchError("Провайдер Brave выбран: укажите braveApiKey в настройках")
    headers = {"X-Subscription-Token": api_key, "Accept": "application/json"}
    params = {"q": query, "count": min(20, max(1, int(max_results)))}
    try:
        async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT) as client:
            response = await client.get(
                "https://api.search.brave.com/res/v1/web/search",
                params=params,
                headers=headers,
            )
    except httpx.HTTPError as exc:
        raise SearchError(f"Brave Search недоступен: {exc.__class__.__name__}") from exc
    if response.status_code in (401, 403):
        raise SearchError(f"Brave Search отклонил ключ braveApiKey ({response.status_code})")
    if response.status_code >= 400:
        raise SearchError(f"Brave Search вернул {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise SearchError("Brave Search вернул не JSON") from exc
    web = payload.get("web") if isinstance(payload, dict) else None
    results = web.get("results") if isinstance(web, dict) else None
    if not isinstance(results, list):
        raise SearchError("В ответе Brave Search нет web.results")
    return results[:max_results]


async def _tavily_search(query: str, max_results: int, api_key: str) -> list[dict[str, Any]]:
    if not api_key:
        raise SearchError("Провайдер Tavily выбран: укажите tavilyApiKey в настройках")
    payload = {
        "query": query,
        "max_results": max(1, int(max_results)),
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT) as client:
            response = await client.post("https://api.tavily.com/search", json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise SearchError(f"Tavily недоступен: {exc.__class__.__name__}") from exc
    if response.status_code in (401, 403):
        raise SearchError(f"Tavily отклонил tavilyApiKey ({response.status_code})")
    if response.status_code >= 400:
        raise SearchError(f"Tavily вернул {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise SearchError("Tavily вернул не JSON") from exc
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise SearchError("В ответе Tavily нет поля results")
    return results[:max_results]


async def web_search(
    query: str,
    max_results: int = 5,
    settings: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Единый вход поиска: провайдер берётся из настроек (searchProvider).

    Возвращает нормализованные ``{title, url, snippet}`` (url — canonical https).
    """
    settings = settings or load_settings()
    query = (query or "").strip()
    if not query:
        return []
    provider = str(settings.get("searchProvider") or DEFAULT_SEARCH_PROVIDER).strip().lower()
    if provider not in SEARCH_PROVIDERS:
        provider = DEFAULT_SEARCH_PROVIDER

    if provider == "ddgs":
        raw = await run_in_threadpool(_ddgs_search, query, max_results)
    elif provider == "searxng":
        raw = await _searxng_search(query, max_results, str(settings.get("searxngUrl") or ""))
    elif provider == "brave":
        raw = await _brave_search(query, max_results, str(settings.get("braveApiKey") or ""))
    else:
        raw = await _tavily_search(query, max_results, str(settings.get("tavilyApiKey") or ""))

    results: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = normalize_url(str(item.get("url") or item.get("href") or ""))
        if not url:
            continue
        results.append(
            {
                "title": str(item.get("title") or "").strip()[:200],
                "url": url,
                "snippet": str(
                    item.get("snippet")
                    or item.get("body")
                    or item.get("content")
                    or item.get("description")
                    or ""
                ).strip()[:600],
            }
        )
    return results


# ---------------------------------------------------------------------------
# Релевантные выдержки из полных страниц (trafilatura-текст из url_cache)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-zа-яё0-9]{3,}", re.IGNORECASE)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+|\n+")


def _query_terms(text: str) -> set[str]:
    return {m.group(0).lower() for m in _TOKEN_RE.finditer(text or "")}


def _trim_to_tokens(text: str, max_tokens: int) -> str:
    if count_tokens(text) <= max_tokens:
        return text
    cut = max(200, int(max_tokens * 4))
    while cut > 200 and count_tokens(text[:cut]) > max_tokens:
        cut = int(cut * 0.85)
    return text[:cut].rstrip() + " […обрезано…]"


def _best_snippet(text: str, terms: set[str], max_tokens: int = MAX_SNIPPET_TOKENS) -> str:
    """Только наиболее релевантные вопросу предложения (до max_tokens токенов).

    Предложения оцениваются пересечением слов с запросом; отобранные сохраняют
    исходный порядок, чтобы выдержка читалась связно.
    """
    text = (text or "").strip()
    if not text:
        return ""
    if count_tokens(text) <= max_tokens:
        return text
    sentences = [s.strip() for s in _SENT_SPLIT_RE.split(text) if len(s.strip()) >= 30]
    if not sentences:
        return _trim_to_tokens(text, max_tokens)
    scored: list[tuple[int, int, str]] = []
    for position, sentence in enumerate(sentences):
        words = {m.group(0).lower() for m in _TOKEN_RE.finditer(sentence)}
        hits = len(words & terms)
        if hits:
            scored.append((-hits, position, sentence))
    if not scored:
        return _trim_to_tokens(" ".join(sentences[:4]), max_tokens)
    scored.sort()
    chosen: list[tuple[int, str]] = []
    used = 0
    for _, position, sentence in scored:
        cost = count_tokens(sentence)
        if used + cost > max_tokens:
            if chosen:
                continue
            return _trim_to_tokens(sentence, max_tokens)
        chosen.append((position, sentence))
        used += cost
        if used >= max_tokens:
            break
    chosen.sort()
    return " ".join(sentence for _, sentence in chosen)


async def gather_search_context(
    question: str,
    queries: list[str],
    *,
    settings: dict[str, Any] | None = None,
    max_sources: int = MAX_SOURCES,
    snippet_tokens: int = MAX_SNIPPET_TOKENS,
    exclude_urls: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Поиск по всем запросам → топ уникальных URL → страницы через trafilatura
    → релевантные выдержки. Пустой список — если найти ничего не удалось.

    ``snippet_tokens`` — размер выдержки на источник (в Deep Research раунды 2+
    короче), ``exclude_urls`` — URL уже найденных источников (переходим на новые).
    """
    settings = settings or load_settings()
    queries = [q.strip() for q in queries if q and q.strip()][:MAX_SEARCH_QUERIES]
    if not queries:
        return []

    batches = await asyncio.gather(
        *(web_search(q, MAX_RESULTS_PER_QUERY, settings) for q in queries),
        return_exceptions=True,
    )
    ok_batches = [b for b in batches if isinstance(b, list)]
    if not ok_batches:
        for batch in batches:
            if isinstance(batch, SearchError):
                raise batch
        return []

    merged: list[dict[str, Any]] = []
    seen: set[str] = set(exclude_urls or ())
    for rank in range(MAX_RESULTS_PER_QUERY):  # round-robin: представитель от каждого запроса
        for batch in ok_batches:
            if rank < len(batch):
                item = batch[rank]
                if item["url"] not in seen:
                    seen.add(item["url"])
                    merged.append(item)
    top = merged[:max_sources]

    pages = await asyncio.gather(
        *(run_in_threadpool(fetch_url_page, item["url"]) for item in top),
        return_exceptions=True,
    )
    terms = _query_terms(question + " " + " ".join(queries))
    sources: list[dict[str, Any]] = []
    for item, page in zip(top, pages):
        page_text = str(page.get("text") or "") if isinstance(page, dict) else ""
        if page_text:
            snippet = _best_snippet(page_text, terms, snippet_tokens)
        else:
            snippet = _trim_to_tokens(item["snippet"], min(250, snippet_tokens))
        if not snippet:
            continue
        page_title = str(page.get("title") or "") if isinstance(page, dict) else ""
        domain = urlparse(item["url"]).netloc
        sources.append(
            {
                "title": (item["title"] or page_title or domain)[:200],
                "url": item["url"],
                "domain": domain,
                "snippet": snippet,
                "tokens": count_tokens(snippet),
            }
        )
    return sources


def build_search_block(sources: list[dict[str, Any]]) -> str:
    """Пронумерованные выдержки + жёсткая инструкция по ссылкам [1], [2]…"""
    if not sources:
        return ""
    parts: list[str] = [
        "Результаты веб-поиска (поиск выполнен перед твоим ответом). Пронумерованные выдержки:",
        "",
    ]
    for index, source in enumerate(sources, start=1):
        parts.append(f"[{index}] {source['title']} ({source['domain']}, {source['url']}):")
        parts.append(str(source["snippet"]))
        parts.append("")
    parts.append(
        "Инструкция по использованию поиска:\n"
        "- Опирайся на эти выдержки, а не на память: свежие факты, цены, версии ПО, "
        "законы и спорные утверждения — только по результатам поиска, не гадай.\n"
        "- Сверяй ключевые факты минимум по 2–3 источникам; при противоречиях между "
        "источниками явно укажи это.\n"
        "- Рядом с каждым утверждением, взятым из поиска, ставь ссылку вида [1], [2] "
        "(номера — как в выдержках выше).\n"
        "- Если в выдержках ответа нет — честно скажи об этом, не выдумывай факты."
    )
    return "\n".join(parts).strip()


# ---------------------------------------------------------------------------
# Deep Research (searchMode=deep): адаптивные 2–3 раунда проверки фактов
# ---------------------------------------------------------------------------

_FOLLOWUP_PROMPT = """Ты планируешь проверку фактов перед финальным ответом.

Вопрос пользователя:
\"\"\"{question}\"\"\"

Уже выполнены поисковые запросы:
{asked}

Найденные фрагменты:
{snippets}

Оцени найденное: каких ключевых фактов не хватает (точные цифры, даты, названия)
и есть ли ПРЯМЫЕ противоречия между источниками. Составь до 2 коротких УТОЧНЯЮЩИХ
поисковых запроса (3–8 слов) только по пробелам и нерешённым расхождениям; не
повторяй уже заданные запросы.

Ответь СТРОГО одним JSON-объектом без пояснений и без markdown:
{{"queries": ["уточняющий запрос 1"], "need_more": true или false, "contradictions": true или false}}
need_more=true — только если без новых фактов ответ будет неполным или спорным.
contradictions=true — только если источники прямо противоречат друг другу."""


def _dedupe_fresh(queries: list[str], asked: list[str]) -> list[str]:
    """Запросы, которых ещё не было (без повторов между собой и относительно asked)."""
    banned = {q.strip().lower() for q in asked}
    fresh: list[str] = []
    for query in queries:
        key = query.strip().lower()
        if not key or key in banned or key in {f.lower() for f in fresh}:
            continue
        fresh.append(query.strip()[:200])
    return fresh[:2]


def fit_sources_to_budget(
    sources: list[dict[str, Any]], budget_tokens: int
) -> list[dict[str, Any]]:
    """Держит суммарный объём выдержек в бюджете (~6-7k токенов).

    Из хвоста срезаются источники последних раундов; нумерация [N] затем идёт по
    итоговому списку, поэтому опоры в ответе модели не «разъезжаются».
    """
    trimmed = list(sources)
    while trimmed and sum(int(s.get("tokens") or 0) for s in trimmed) > budget_tokens:
        trimmed.pop()
    return trimmed


async def plan_followup_queries(
    question: str,
    sources: list[dict[str, Any]],
    asked: list[str],
    *,
    base_url: str,
    api_key: str,
    model: str,
) -> tuple[list[str], bool, bool]:
    """Анализ найденного: возвращает (уточняющие запросы, нужны ли ещё раунды, есть ли противоречия)."""
    snippets = "\n\n".join(
        f"[{index}] {source['domain']} — {source['title']}:\n{source['snippet'][:400]}"
        for index, source in enumerate(sources, start=1)
    )
    decision = await _ask_llm_for_json(
        base_url,
        api_key,
        model,
        _FOLLOWUP_PROMPT.format(
            question=question[:1500],
            asked="\n".join(f"- {q}" for q in asked),
            snippets=snippets[:9000],
        ),
    )
    if not decision:
        return [], False, False
    raw = decision.get("queries")
    queries = _clean_queries(raw if isinstance(raw, list) else [])
    return (
        _dedupe_fresh(queries, asked),
        bool(decision.get("need_more")),
        bool(decision.get("contradictions")),
    )


async def deep_research_events(
    question: str,
    *,
    base_url: str,
    api_key: str,
    model: str,
    settings: dict[str, Any] | None = None,
):
    """Async-генератор Deep Research: по событию ``round`` на раунд + финальное ``done``.

    Раунд 1 — 2–3 широких запроса (выдержки ~500 токенов на источник).
    Раунд 2 — всегда: модель анализирует выдачу и формулирует уточнения.
    Раунд 3 — только если модель сообщила о прямых противоречиях или отсутствии
    ключевых фактов. Суммарный бюджет выдержек — SEARCH_DEEP_BUDGET_TOKENS.
    """
    settings = settings or load_settings()
    round1 = await plan_web_search(
        question, mode="always", base_url=base_url, api_key=api_key, model=model
    )
    round1 = (round1 or [])[:SEARCH_DEEP_ROUND1_QUERIES] or [question[:200]]
    queries = list(round1)
    sources = await gather_search_context(
        question, round1, settings=settings, max_sources=MAX_SOURCES + 1
    )
    yield {
        "type": "round",
        "round": 1,
        "queries": round1,
        "found": len(sources),
        "totalSources": len(sources),
    }
    if not sources:
        yield {"type": "done", "queries": queries, "sources": []}
        return

    need_more = True  # раунд 2 выполняется всегда
    contradictions = False
    for round_no in range(2, SEARCH_DEEP_ROUNDS + 1):
        if round_no > 2 and not (need_more or contradictions):
            break
        followups, need_more, contradictions = await plan_followup_queries(
            question, sources, queries, base_url=base_url, api_key=api_key, model=model
        )
        if not followups and round_no == 2:
            followups = _dedupe_fresh(_fallback_queries(question), queries)
        if not followups:
            break
        new_sources = await gather_search_context(
            question,
            followups,
            settings=settings,
            max_sources=3,
            snippet_tokens=SEARCH_DEEP_SHORT_SNIPPET_TOKENS,
            exclude_urls={source["url"] for source in sources},
        )
        queries += followups
        sources = fit_sources_to_budget(
            sources + new_sources, SEARCH_DEEP_BUDGET_TOKENS
        )
        yield {
            "type": "round",
            "round": round_no,
            "queries": followups,
            "found": len(new_sources),
            "totalSources": len(sources),
        }
    yield {"type": "done", "queries": queries, "sources": sources}


# ---------------------------------------------------------------------------
# needed / запросы: быстрый классификатор + LLM-проверка (auto|always)
# ---------------------------------------------------------------------------

_FRESH_HINT_RE = re.compile(
    "|".join(
        (
            r"\b(?:цена|цены|цене|цену|стоимость|стоимости|курс|курса|курсы|обмен\s+валют|тариф|тарифы|скидка|скидки)\b",
            r"\b(?:новости|новостной|свежие|недавн\w*|сегодня|вчера|на\s+сегодня|на\s+этой\s+неделе)\b",
            r"\b(?:актуальн\w*|текущ\w*|последние)\b",
            r"\b(?:версия|версии|версию|релиз|выпуск|обновление|обновления|обновил\w*)\b",
            r"\b(?:закон|закона|законам|законопроект|поправка|поправки|вступил\s+в\s+силу|санкции|санкций|решение\s+суда)\b",
            r"\b(?:погода|погоде|прогноз|матч|матча|турнир|турнира|чемпионат|рейтинг|рейтинге|выборы|выборам|голосование)\b",
            r"\b(?:найди\s+в\s+интернете|погугли|проверь\s+в\s+сети|ищи\s+в\s+сети|сколько\s+сейчас|кто\s+сейчас)\b",
            r"\b(?:news|price|prices|current|latest|version|release|released|today|weather)\b",
            r"\b20(?:2[4-9]|[3-9]\d)\b",
        )
    ),
    re.IGNORECASE,
)

_CLASSIFY_PROMPT = """Определи, нужен ли веб-поиск, чтобы достоверно ответить на запрос пользователя.

Жёсткая директива: не гадай и не полагайся на память поиска. Поиск ОБЯЗАТЕЛЕН, если запрос
касается: свежих или меняющихся фактов, новостей, цен и курсов, версий и релизов ПО,
законов и поправок, спортивных счетов, погоды, всего, что могло измениться после твоего
обучения, а также спорных и сомнительных утверждений в запросе. При любых сомнениях — ищи.

Запрос:
\"\"\"{question}\"\"\"

Ответь СТРОГО одним JSON-объектом без пояснений и без markdown:
{{"search": true или false, "queries": ["2–3 коротких поисковых запроса на языке запроса"]}}
Если search=false, queries может быть пустым."""

_PLANNER_PROMPT = """Веб-поиск будет выполнен ПЕРЕД ответом на этот запрос. Сформулируй 2–3 разных
поисковых запроса, которые максимально покроют тему (на языке запроса; для названий продуктов,
библиотек и терминов допустим английский вариант). Не задавай вопросов — только готовые запросы.

Запрос:
\"\"\"{question}\"\"\"

Ответь СТРОГО одним JSON-объектом без пояснений и без markdown:
{{"search": true, "queries": ["запрос 1", "запрос 2", "запрос 3"]}}"""

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def _normalize_api_base(value: str) -> str:
    """Локальная нормализация Base URL (без импорта llm — во избежание цикла)."""
    url = (value or "").strip().rstrip("/")
    if not url:
        return ""
    if "://" not in url:
        url = f"http://{url}"
    path = urlparse(url).path.rstrip("/")
    if path and re.search(r"/v\d+[a-z]*$", path, re.IGNORECASE):
        return url
    return f"{url}/v1"


async def _ask_llm_for_json(
    base_url: str, api_key: str, model: str, prompt: str
) -> dict[str, Any] | None:
    """Один дешёвый не-стриминговый вызов локальной модели, ожидающий JSON."""
    base = _normalize_api_base(base_url)
    if not base or not model:
        return None
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "temperature": 0.0,
        "max_tokens": 800,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(timeout=CLASSIFY_TIMEOUT) as client:
            response = await client.post(f"{base}/chat/completions", json=payload, headers=headers)
        if response.status_code >= 400:
            return None
        data = response.json()
        choice = (data.get("choices") or [{}])[0] if isinstance(data, dict) else {}
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):  # мультимодальный формат some servers
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
    except Exception as exc:
        logger.debug("Поиск: LLM-классификатор недоступен: %s", exc)
        return None
    match = _JSON_RE.search(str(content or ""))
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _clean_queries(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    queries: list[str] = []
    for item in raw:
        text = re.sub(r"^[\s\-–—»\"'`]+|[\s\"'`,;]+$", "", str(item or "")).strip()
        if text and text.lower() not in {q.lower() for q in queries}:
            queries.append(text[:200])
    return queries[:MAX_SEARCH_QUERIES]


def _fallback_queries(question: str) -> list[str]:
    words = question.split()
    short = " ".join(words[:14]) if len(words) > 14 else question
    queries = [short.strip()]
    year = time.strftime("%Y")
    if year not in queries[0]:
        queries.append(f"{queries[0]} {year}")
    return queries[:MAX_SEARCH_QUERIES]


async def plan_web_search(
    question: str,
    *,
    mode: str,
    base_url: str,
    api_key: str,
    model: str,
) -> list[str]:
    """Готовит поисковые запросы. [] — в auto-режиме поиск не нужен."""
    question = (question or "").strip()
    if not question:
        return []
    mode = (mode or "auto").strip().lower()

    if mode == "always":
        decision = await _ask_llm_for_json(
            base_url, api_key, model, _PLANNER_PROMPT.format(question=question[:2000])
        )
        queries = _clean_queries((decision or {}).get("queries"))
        return queries or _fallback_queries(question)

    # --- auto ---
    if _FRESH_HINT_RE.search(question):
        decision = await _ask_llm_for_json(
            base_url, api_key, model, _PLANNER_PROMPT.format(question=question[:2000])
        )
        queries = _clean_queries((decision or {}).get("queries"))
        return queries or [question[:200]]

    decision = await _ask_llm_for_json(
        base_url, api_key, model, _CLASSIFY_PROMPT.format(question=question[:2000])
    )
    if not decision or not decision.get("search"):
        return []
    queries = _clean_queries(decision.get("queries"))
    return queries or [question[:200]]
