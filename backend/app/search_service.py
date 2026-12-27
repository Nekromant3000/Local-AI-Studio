"""Мульти-поисковик: локальный стек SearXNG + Crawl4AI (Docker, по умолчанию) /
DuckDuckGo (ddgs) / SearXNG / Brave / Tavily + контекст выдачи.

Единая точка входа ``web_search()`` нормализует результаты всех провайдеров к
виду ``{title, url, snippet}``. Страницы из топ-4 выдачи скачиваются существующим
URL-парсером (``url_context``: httpx + trafilatura + кэш ``data/url_cache/``), а
в контекст модели уходят только наиболее релевантные вопросу фрагменты
(~``MAX_SNIPPET_TOKENS`` токенов на источник) — чтобы поиск не раздувал окно.

Режимы (``searchMode``): ``auto`` — быстрый классификатор + LLM-проверка
необходимости поиска; ``always`` — 2–3 поисковых запроса перед каждым ответом;
``deep`` — адаптивный Deep Research: раунд широких запросов, затем уточнения по
найденному (правило «Детектив»/Follow the Lead: если найдена главная канала/
профиля автора, а не конкретный ролик/пост — раунды 2–3 ведут след автора по
нику и кросс-платформам) и, при противоречиях, третий раунд (бюджет контекста
~6-7k токенов). В конце обработки результатов КАЖДОГО раунда (и в однопроходном
режиме Авто/Always тоже), если среди ссылок найдена страница YouTube-канала, а
прямого ролика с ключевыми словами вопроса ещё нет, подтягивается свежая лента
канала (последние видео/Shorts, провайдер ``youtube_channel_feed``). Если
oEmbed подтвердил точное совпадение заголовка ленты с вопросом — Deep
Research сразу завершает цикл раундов и переходит к генерации ответа. При отборе
URLs раундов уточнения прямые ссылки на конкретные
видео/посты (``/watch?v=``, ``/shorts/``, ``/video/``, ``/status/``, ``/posts/``)
ставятся выше главных страниц каналов/профилей (``/@…``, ``/channel/…``), и с
раунда берётся до 4–5 лучших URL; для видео-тем уточняющие раунды параллельно
опрашивают SearXNG в категории ``videos`` (прямые ссылки на ролики TikTok и
YouTube Shorts).

Во всех режимах планер формирует структурированный набор из 3 запросов:
2 прямых смешанных (Hypothesis-Driven — знания модели о датах, разработчиках,
версиях + операторы ``site:``/``filetype:``, но без выдуманных URL) и 1
«боковой» (Lateral Look — смежные модификации, альтернативные названия,
новинки линейки). Для старых тем (1980–2015 гг.: прошлые события, конференции,
удалённые сайты, ретро-документы) один из запросов уходит в архив Wayback
Machine (``site:web.archive.org`` / ``archive.org`` + точный год + ключевые
слова). Для медиа-запросов (видео, ролики, стримы, обзоры, музыка,
картинки) дополнительно опрашиваются категории ``videos``/``images`` SearXNG, а
полноразмерные картинки берутся из ``media.images`` Crawl4AI — карточки
уходят в метаданные ответа (``media``). Финальный текст модели защищён от
дублирующего раздела «Источники»: инструкция в ``build_search_block`` его
запрещает, а ``strip_trailing_sources`` вырезает, если модель всё же
сгенерировала список ссылок в конце.

Зависания исключены жёсткими таймаутами (поиск — 8 с, скачивание страницы — 6 с),
а при отказе или пустой выдаче поисковика включается цепочка резервного поиска без
зависимости от ``ddgs``: HTML-версия DuckDuckGo (``html.duckduckgo.com/html/`` +
BeautifulSoup4) → Wikipedia API (``ru``/``en``). Все попытки пишутся в диагностику
(``attempts``/``error``), которая уходит вместе с результатами поиска.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import httpx
from starlette.concurrency import run_in_threadpool

from .config import (
    DEFAULT_SEARCH_PROVIDER,
    DEFAULT_SHOP_CITY,
    DEFAULT_SHOP_MODE,
    DEFAULT_SHOP_SCOPE,
    SEARCH_DEEP_BUDGET_TOKENS,
    SEARCH_DEEP_ROUND1_QUERIES,
    SEARCH_DEEP_ROUNDS,
    SEARCH_DEEP_SHORT_SNIPPET_TOKENS,
    SEARCH_PROVIDERS,
    SHOP_MODES,
    SHOP_SCOPES,
    load_settings,
)
from .tokens import count_tokens
from .url_context import fetch_url_page, normalize_url

logger = logging.getLogger(__name__)

MAX_SEARCH_QUERIES = 3
MAX_RESULTS_PER_QUERY = 5
MAX_SOURCES = 4  # страниц скачивается и очищается
MAX_SNIPPET_TOKENS = 500  # релевантный фрагмент на источник

# Жёсткие таймауты: поиск не должен вешать генерацию. 8 секунд на весь поиск
# целиком (основной провайдер + резервные ступени), 6 секунд на скачивание страницы.
SEARCH_TIMEOUT_SECONDS = 8.0
PAGE_TIMEOUT_SECONDS = 6.0
SEARCH_TIMEOUT = httpx.Timeout(SEARCH_TIMEOUT_SECONDS, connect=6.0)
# ddgs отвязывает себе только часть бюджета — остальное время резервные ступени.
DDGS_TIMEOUT_SECONDS = 4.0
# Ниже какого остатка бюджета этап уже не имеет смысла.
STAGE_MIN_BUDGET = 0.5
CLASSIFY_TIMEOUT = httpx.Timeout(45.0, connect=8.0)

DDG_HTML_URL = "https://html.duckduckgo.com/html/"
WIKI_LANGS = ("ru", "en")
# Wikimedia отдаёт 403 без User-Agent и 429 фейковым «браузерным» UA — для API
# нужен честный описательный агент (https://w.wiki/4wJS).
WIKI_USER_AGENT = "Local-AI-Studio/1.0 (local LLM assistant, web search fallback)"
WIKI_RETRY_SECONDS = 1.2
# Признаки антибот-страницы DuckDuckGo (тогда сразу уходим в Wikipedia API).
_BLOCK_HINTS = ("anomaly-modal", "challenge-form", "unusual traffic", "if this error persists")

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class SearchError(RuntimeError):
    """Понятная пользователю ошибка поиска (не валит генерацию — роутер её показывает)."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Диагностика: чем именно закончилась цепочка поиска (кто ответил, кто упал)
# ---------------------------------------------------------------------------

def _new_diagnostics(provider: str = "") -> dict[str, Any]:
    return {"provider": provider, "used": "", "attempts": [], "error": ""}


def _record_attempt(
    diagnostics: dict[str, Any], provider: str, started: float, results: int = 0, error: str = ""
) -> None:
    diagnostics["attempts"].append(
        {
            "provider": provider,
            "results": int(results),
            "ms": int((time.perf_counter() - started) * 1000),
            "error": str(error or ""),
        }
    )


def _diagnostics_summary(diagnostics: dict[str, Any]) -> str:
    """Одна строка с точной картиной по всем попыткам: провайдер, результат, ошибка."""
    parts: list[str] = []
    for attempt in diagnostics.get("attempts") or []:
        text = f"{attempt.get('provider')}: {attempt.get('results')} рез. / {attempt.get('ms')} мс"
        if attempt.get("error"):
            text += f" — {attempt['error']}"
        parts.append(text)
    return " → ".join(parts)


# ---------------------------------------------------------------------------
# Провайдеры: все возвращают «сырые» словари, которые нормализует web_search
# ---------------------------------------------------------------------------

def _browser_headers() -> dict[str, str]:
    return {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru,en-US;q=0.8,en;q=0.6",
    }


def _region(query: str) -> str:
    return "ru-ru" if re.search(r"[а-яё]", query, re.IGNORECASE) else "wt-wt"


def _ddgs_search(query: str, max_results: int) -> list[dict[str, Any]]:
    """Бесплатный поиск DuckDuckGo (наследник duckduckgo_search), без ключей.

    Синхронная функция — запускается в пуле потоков, сверху ограничена
    ``SEARCH_TIMEOUT_SECONDS`` (см. ``_provider_results``).
    """
    try:
        from ddgs import DDGS
    except ImportError as exc:  # pragma: no cover
        raise SearchError(
            "Библиотека ddgs не установлена: backend\\.venv\\Scripts\\python.exe -m pip install ddgs"
        ) from exc
    try:
        with DDGS(timeout=DDGS_TIMEOUT_SECONDS) as ddgs:
            return list(
                ddgs.text(
                    query, region=_region(query), safesearch="moderate", max_results=max_results
                )
            )
    except Exception as exc:
        raise SearchError(
            f"DuckDuckGo (ddgs) не ответил ({exc.__class__.__name__})"
        ) from exc


async def _ddgs_search_async(query: str, max_results: int) -> list[dict[str, Any]]:
    """ddgs в пуле потоков; висящий поток поиск не держит (бюджет — в ``_run_stage``)."""
    return await run_in_threadpool(_ddgs_search, query, max_results)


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


# ---------------------------------------------------------------------------
# Резервный поиск без ddgs: HTML-выдача DuckDuckGo → Wikipedia API
# ---------------------------------------------------------------------------

def _parse_html(html: str):
    """BeautifulSoup4 (lxml, при отсутствии — html.parser)."""
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:  # pragma: no cover
        raise SearchError(
            "BeautifulSoup4 не установлена: "
            "backend\\.venv\\Scripts\\python.exe -m pip install beautifulsoup4 lxml"
        ) from exc
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def _unwrap_ddg_href(href: str) -> str:
    """Разворачивает редирект DuckDuckGo (//duckduckgo.com/l/?uddg=…) в прямой URL."""
    href = (href or "").strip()
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    if "duckduckgo.com/l/" in href:
        target = (parse_qs(urlparse(href).query).get("uddg") or [""])[0]
        return unquote(target)
    return href


async def _ddg_html_fetch(query: str, method: str = "POST") -> str:
    """POST (метод по умолчанию) или GET на html.duckduckgo.com с браузерным UA."""
    headers = _browser_headers()
    headers["Referer"] = "https://duckduckgo.com/"
    params = {"q": query, "kl": _region(query)}
    try:
        async with httpx.AsyncClient(
            timeout=SEARCH_TIMEOUT, follow_redirects=True, headers=headers
        ) as client:
            if method.upper() == "POST":
                response = await client.post(DDG_HTML_URL, data=params)
            else:
                response = await client.get(DDG_HTML_URL, params=params)
    except httpx.HTTPError as exc:
        raise SearchError(f"DuckDuckGo HTML {method}: {exc.__class__.__name__}") from exc
    if response.status_code >= 400:
        raise SearchError(f"DuckDuckGo HTML {method}: HTTP {response.status_code}")
    return response.text


def _ddg_html_parse(html: str, max_results: int) -> list[dict[str, Any]]:
    """Разбор выдачи: <a class="result__a"> (заголовок+ссылка) и <a class="result__snippet">."""
    if not html:
        return []
    soup = _parse_html(html)
    results: list[dict[str, Any]] = []
    for anchor in soup.select("a.result__a"):
        url = normalize_url(_unwrap_ddg_href(str(anchor.get("href") or "")))
        if not url:
            continue
        title = anchor.get_text(" ", strip=True)
        snippet = ""
        container = anchor.find_parent(class_="result") or anchor.parent
        if container is not None:
            tag = container.select_one("a.result__snippet") or container.select_one(
                ".result__snippet"
            )
            if tag:
                snippet = tag.get_text(" ", strip=True)
        results.append({"title": title, "url": url, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


async def _ddg_html_search(query: str, max_results: int) -> list[dict[str, Any]]:
    """Резервный DuckDuckGo без библиотеки ddgs: POST, при пустоте — GET."""
    errors: list[str] = []
    html = ""
    for method in ("POST", "GET"):
        try:
            html = await _ddg_html_fetch(query, method)
        except SearchError as exc:
            errors.append(exc.message)
            continue
        results = _ddg_html_parse(html, max_results)
        if results:
            return results
    lowered = html[:20000].lower()
    hint = next((hint for hint in _BLOCK_HINTS if hint in lowered), "")
    detail = (
        "; ".join(errors)
        if errors
        else "0 результатов"
        + (f" (антибот-фильтр: {hint})" if hint else f" ({len(html)} байт выдачи)")
    )
    raise SearchError(f"DuckDuckGo HTML: {detail}")


def _strip_tags(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", value or "")).strip()


def _retry_wait(deadline: float | None) -> float:
    """Сколько можно спать, не выходя за бюджет поиска (0 — спать уже нельзя)."""
    if deadline is None:
        return WIKI_RETRY_SECONDS
    remaining = deadline - asyncio.get_running_loop().time()
    return remaining - STAGE_MIN_BUDGET if remaining > STAGE_MIN_BUDGET + 0.3 else 0.0


async def _wikipedia_request(
    lang: str, query: str, limit: int, deadline: float | None
) -> list[dict[str, Any]]:
    """Один язык Википедии: action=query&list=search (одна мягкая ретрай на 429)."""
    api = f"https://{lang}.wikipedia.org/w/api.php"
    params = {
        "action": "query",
        "list": "search",
        "format": "json",
        "formatversion": 1,
        "srsearch": query,
        "srlimit": limit,
        "srprop": "snippet",
    }
    headers = {
        "User-Agent": WIKI_USER_AGENT,
        "Api-User-Agent": WIKI_USER_AGENT,
        "Accept": "application/json",
        "Accept-Language": "ru,en;q=0.8",
    }
    failure = f"{lang}.wikipedia.org: поиск не удался"
    retries_left = 1
    while True:
        try:
            async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT, headers=headers) as client:
                response = await client.get(api, params=params)
        except httpx.HTTPError as exc:
            failure = f"{lang}.wikipedia.org: {exc.__class__.__name__}"
            break
        if response.status_code == 429 and retries_left:
            wait = min(WIKI_RETRY_SECONDS, _retry_wait(deadline))
            retries_left -= 1
            if wait <= 0:
                failure = f"{lang}.wikipedia.org: HTTP 429 (бюджет поиска исчерпан)"
                break
            failure = f"{lang}.wikipedia.org: HTTP 429 (ретрай через {wait:.1f} с)"
            await asyncio.sleep(wait)
            continue
        if response.status_code >= 400:
            failure = f"{lang}.wikipedia.org: HTTP {response.status_code}"
            break
        try:
            payload = response.json()
        except ValueError:
            failure = f"{lang}.wikipedia.org: ответ не JSON"
            break
        block = payload.get("query") if isinstance(payload, dict) else None
        entries = block.get("search") if isinstance(block, dict) else None
        if not isinstance(entries, list):
            failure = f"{lang}.wikipedia.org: нет query.search"
            break
        results: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            if not title:
                continue
            results.append(
                {
                    "title": f"{title} — Википедия",
                    "url": normalize_url(
                        f"https://{lang}.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"
                    ),
                    "snippet": _strip_tags(str(entry.get("snippet") or "")),
                }
            )
        return results
    raise SearchError(failure)


async def _wikipedia_search(
    query: str, max_results: int, deadline: float | None = None
) -> list[dict[str, Any]]:
    """Wikipedia API (ru, затем en): проверенные факты, когда поисковик заблокирован."""
    limit = max(1, min(10, int(max_results)))
    results: list[dict[str, Any]] = []
    failures: list[str] = []
    for lang in WIKI_LANGS:
        try:
            results += await _wikipedia_request(lang, query, limit, deadline)
        except SearchError as exc:
            failures.append(exc.message)
        if len(results) >= limit:
            break
    if not results:
        raise SearchError(
            "Wikipedia API не дал результатов"
            + (f": {'; '.join(failures)}" if failures else f" по запросу «{query}»")
        )
    return results[:max_results]


async def _searxng_crawl_search(query: str, max_results: int) -> list[dict[str, Any]]:
    """Локальный стек «SearXNG + Crawl4AI»: при необходимости поднимает SearXNG
    (docker compose up -d searxng) и локальный сервер crawl4ai_server.py,
    затем ищет через локальный SearXNG JSON API. Запросы с ``site:``-операторами
    при пустой выдаче повторяются без них (движки на цепочках операторов
    дают ноль) — поиск не отдаёт 0 при живом интернете."""
    from .services import searxng_crawl

    try:
        await searxng_crawl.ensure_search_stack()
        return await searxng_crawl.searxng_search_with_fallback(query, limit=max_results)
    except Exception as exc:
        raise SearchError(f"SearXNG + Crawl4AI (локально): {exc}") from exc


async def _provider_results(
    provider: str, query: str, max_results: int, settings: dict[str, Any]
) -> list[dict[str, Any]]:
    """Один вызов выбранного провайдера из настроек (без резервных цепочек)."""
    if provider == "searxng_crawl":
        return await _searxng_crawl_search(query, max_results)
    if provider == "ddgs":
        return await _ddgs_search_async(query, max_results)
    if provider == "searxng":
        return await _searxng_search(query, max_results, str(settings.get("searxngUrl") or ""))
    if provider == "brave":
        return await _brave_search(query, max_results, str(settings.get("braveApiKey") or ""))
    return await _tavily_search(query, max_results, str(settings.get("tavilyApiKey") or ""))


def _normalize_results(
    raw: list[dict[str, Any]], provider: str
) -> list[dict[str, Any]]:
    """Любая выдача провайдеров → {title, url, snippet, provider[, author,
    publishedDate]} (url — canonical https)."""
    results: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = normalize_url(str(item.get("url") or item.get("href") or ""))
        if not url:
            continue
        result: dict[str, Any] = {
            "title": str(item.get("title") or "").strip()[:200],
            "url": url,
            "snippet": str(
                item.get("snippet")
                or item.get("body")
                or item.get("content")
                or item.get("description")
                or ""
            ).strip()[:600],
            "provider": provider,
        }
        # Автор/канал и дата публикации: SearXNG отдаёт их для YouTube и свежих
        # новостей — без них модель не понимает, ЧТО за источник перед ней.
        author = str(item.get("author") or item.get("channel") or "").strip()
        if author:
            result["author"] = author[:120]
        published = str(item.get("publishedDate") or "").strip()
        if published:
            result["publishedDate"] = published[:40]
        results.append(result)
    return results


async def _run_stage(
    make_coro: Callable[[], Awaitable[list[dict[str, Any]]]],
    stage: str,
    deadline: float,
    diagnostics: dict[str, Any],
) -> list[dict[str, Any]]:
    """Один этап поиска в остатке бюджета: вся цепочка — не дольше 8 секунд."""
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= STAGE_MIN_BUDGET:
        raise SearchError(
            f"Этап «{stage}» пропущен: бюджет поиска {SEARCH_TIMEOUT_SECONDS:g} с исчерпан "
            f"({_diagnostics_summary(diagnostics)})"
        )
    try:
        return await asyncio.wait_for(make_coro(), timeout=remaining)
    except asyncio.TimeoutError as exc:
        raise SearchError(
            f"«{stage}» не ответил за {remaining:.1f} с (жёсткий таймаут поиска)"
        ) from exc


async def _search_with_fallback(
    query: str, max_results: int, settings: dict[str, Any], diagnostics: dict[str, Any]
) -> list[dict[str, Any]]:
    """Основной провайдер → HTML DuckDuckGo → Wikipedia API.

    ddgs стабилен лишь частично (антибот-фильтры), поэтому ошибка или пустая выдача
    основного провайдера не считаются концом поиска: запускаются резервные источники.
    Ошибки конфигурации (не задан ключ/адрес у brave, tavily, searxng) не маскируются.
    Вся цепочка укладывается в ``SEARCH_TIMEOUT_SECONDS`` (жёсткие 8 секунд).
    """
    provider = str(settings.get("searchProvider") or DEFAULT_SEARCH_PROVIDER).strip().lower()
    if provider not in SEARCH_PROVIDERS:
        provider = DEFAULT_SEARCH_PROVIDER
    diagnostics["provider"] = provider
    deadline = asyncio.get_running_loop().time() + SEARCH_TIMEOUT_SECONDS

    started = time.perf_counter()
    try:
        raw = await _run_stage(
            lambda: _provider_results(provider, query, max_results, settings),
            provider,
            deadline,
            diagnostics,
        )
    except SearchError as exc:
        _record_attempt(diagnostics, provider, started, 0, exc.message)
        diagnostics["error"] = exc.message
        if provider in ("searxng", "brave", "tavily"):
            raise  # адрес/ключ чинятся в настройках, а не резервным поиском
        # ddgs и локальный стек searxng_crawl могут отказать (антибот, локальный
        # сервер crawl4ai ещё стартует) — уходим в резервную цепочку вместо
        # фатальной ошибки.
    else:
        results = _normalize_results(raw, provider)
        _record_attempt(diagnostics, provider, started, len(results))
        if results:
            diagnostics["used"] = provider
            diagnostics["error"] = ""
            return results

    for name, make_coro in (
        ("duckduckgo-html", lambda: _ddg_html_search(query, max_results)),
        ("wikipedia", lambda: _wikipedia_search(query, max_results, deadline)),
    ):
        started = time.perf_counter()
        try:
            raw = await _run_stage(make_coro, name, deadline, diagnostics)
        except SearchError as exc:
            _record_attempt(diagnostics, name, started, 0, exc.message)
            continue
        results = _normalize_results(raw, name)
        _record_attempt(diagnostics, name, started, len(results))
        if results:
            diagnostics["used"] = name
            diagnostics["error"] = ""  # резервный источник отработал — итоговой ошибки нет
            return results

    diagnostics["error"] = (
        f"Поиск не дал результатов по запросу «{query}»: {_diagnostics_summary(diagnostics)}"
    )
    logger.warning("%s", diagnostics["error"])
    return []


async def web_search(
    query: str,
    max_results: int = 5,
    settings: dict[str, Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Единый вход поиска: провайдер из настроек + автоматические резервные источники.

    Возвращает нормализованные ``{title, url, snippet, provider}`` (url — canonical
    https). В ``diagnostics`` (если передан dict) попадает точная картина attempts:
    кто отвечал, сколько результатов и какая ошибка на каждой ступени цепочки.
    """
    settings = settings or load_settings()
    query = (query or "").strip()
    if not query:
        return []
    diag = diagnostics if isinstance(diagnostics, dict) else _new_diagnostics()
    return await _search_with_fallback(query, max_results, settings, diag)


# ---------------------------------------------------------------------------
# Медиа (videos / images): категории SearXNG + полноразмерные картинки Crawl4AI
# ---------------------------------------------------------------------------

MEDIA_LIMIT_PER_CATEGORY = 6
# Сколько карточек изображений обогащать полноразмерными media.images из
# Crawl4AI (каждый обход — до MEDIA_ENRICH_TIMEOUT секунд, best-effort).
MEDIA_ENRICH_LIMIT = 2
MEDIA_ENRICH_TIMEOUT = 12.0

# Запрос касается видео, роликов, стримов, обзоров, музыки или картинок?
_MEDIA_INTENT_RE = re.compile(
    r"\b(?:видео|видосик\w*|ролик\w*|стрим\w*|трансляци\w*|обзор\w*"
    r"|музык\w*|песн\w*|трек\w*|клип\w*|альбом\w*"
    r"|картинк\w*|фото|фотограф\w*|изображени\w*"
    r"|video|videos|stream|streaming|review|unboxing|music|song|track|clip"
    r"|image|images|photo|photos|picture"
    r"|youtube|ютуб\w*|twitch|vimeo)\b",
    re.IGNORECASE,
)


def wants_media(question: str) -> bool:
    """Запрос касается видео, роликов, стримов, обзоров, музыки или картинок?"""
    return bool(_MEDIA_INTENT_RE.search(question or ""))


async def collect_media_cards(
    question: str,
    queries: list[str],
    *,
    settings: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Медиа-карточки для фронтенда: категории ``videos`` / ``images`` SearXNG.

    Запускается, только когда запрос медиа-тематический (``wants_media``) и
    провайдер — локальный стек ``searxng_crawl``: опрашивает SearXNG в
    категориях videos и images, а верхние карточки изображений обогащает
    полноразмерными ``media.images`` из Crawl4AI. Карточка::

        {"title", "url", "category", "thumbnail", "images": [src, ...],
         "author"?, "publishedDate"?, "duration"?}

    Возвращает ``{"videos": [...], "images": [...]}``; при отказе, чужом
    провайдере или не-медиа-запросе — ``{}`` (медиа не ломает основной поиск).
    """
    settings = settings or load_settings()
    provider = str(settings.get("searchProvider") or DEFAULT_SEARCH_PROVIDER).strip().lower()
    if provider != "searxng_crawl" or not wants_media(question):
        return {}
    from .services import searxng_crawl

    try:
        stack = await searxng_crawl.ensure_search_stack(wait_ready_seconds=10.0)
        if not stack.get("searxng"):
            return {}
    except Exception as exc:
        logger.debug("Медиа: стек SearXNG недоступен: %s", exc)
        return {}

    base_query = next((q.strip() for q in queries if q and q.strip()), "") or str(question).strip()
    base_query = base_query[:200]

    async def _category(category: str) -> list[dict[str, Any]]:
        try:
            raw = await searxng_crawl.searxng_media_search(
                base_query, category, limit=MEDIA_LIMIT_PER_CATEGORY
            )
        except Exception as exc:
            logger.debug("Медиа: категория %s не ответила: %s", category, exc)
            return []
        cards: list[dict[str, Any]] = []
        for item in raw:
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            card: dict[str, Any] = {
                "title": str(item.get("title") or "").strip()[:200],
                "url": url,
                "category": category,
                "thumbnail": str(item.get("thumbnail") or "").strip(),
                "images": [],
            }
            # Канал/автор, дата публикации и длительность — для галереи на
            # фронтенде и чтобы модель видела, ЧЬЁ это видео.
            author = str(item.get("author") or "").strip()
            if author:
                card["author"] = author[:120]
            published = str(item.get("publishedDate") or "").strip()
            if published:
                card["publishedDate"] = published[:40]
            duration = str(item.get("duration") or "").strip()
            if duration:
                card["duration"] = duration[:16]
            cards.append(card)
        return cards[:MEDIA_LIMIT_PER_CATEGORY]

    videos, images = await asyncio.gather(_category("videos"), _category("images"))
    media: dict[str, list[dict[str, Any]]] = {}
    if videos:
        media["videos"] = videos
    if images:
        media["images"] = images

    # Полноразмерные картинки: верхние карточки изображений открываем через
    # Crawl4AI (media.images результата /crawl) с коротким таймаутом —
    # best-effort, при сбое карточка остаётся с превью SearXNG.
    for card in images[:MEDIA_ENRICH_LIMIT]:
        try:
            page = await asyncio.wait_for(
                searxng_crawl.crawl4ai_fetch(card["url"]), timeout=MEDIA_ENRICH_TIMEOUT
            )
            card["images"] = [str(src) for src in (page.get("images") or [])][:6]
        except Exception:
            continue
    return media


# ---------------------------------------------------------------------------
# Вайб-шопинг (Этапы 1–2): карточки товаров, двухвекторный планировщик, План Б
# ---------------------------------------------------------------------------

# Сколько карточек отдаём фронтенду и сколько URL-кандидатов обходим через
# Crawl4AI (каждый обход — до SHOP_FETCH_TIMEOUT секунд, best-effort, параллельно).
SHOP_PRODUCTS_LIMIT = 6
SHOP_CANDIDATE_LIMIT = 10
SHOP_FETCH_TIMEOUT = 15.0
# Этап 2: планировщик — максимум запросов Векторов A+B на один витринный поиск.
SHOP_PLANNER_QUERIES_LIMIT = 4
# Этап 2: План Б — сколько URL-кандидатов обходить и сколько слотов витрины
# зарезервировать под карточки аналогов/соседних конфигураций.
SHOP_BACKUP_CANDIDATE_LIMIT = 6
SHOP_BACKUP_KEEP = 2

# Запрос про покупки/товары/площадки? Режим «Авто» запускает витрину только
# при срабатывании; режим «Включён» — всегда.
_SHOPPING_INTENT_RE = re.compile(
    r"\b(?:купить|покупк\w*|приобрест\w*|заказать|заказ\w*|корзин\w*|"
    r"цен\w*|стоимост\w*|сколько\s+стоит|магазин\w*|маркетплейс\w*|"
    r"распродаж\w*|скидк\w*|"
    r"wildberries|озон|ozon|яндекс\s+маркет|yandex\s+market|"
    r"dns-shop|ситилинк|citilink|мвидео|mvideo|эльдорадо|eldorado|re-store)\b",
    re.IGNORECASE,
)


def wants_shopping(question: str) -> bool:
    """Запрос касается покупки/товара/цены или торговая площадка упомянута?"""
    return bool(_SHOPPING_INTENT_RE.search(question or ""))


# ---------------------------------------------------------------------------
# Вайб-шопинг (Этап 2): планировщик запросов A/B/C, План Б, независимые обзоры
# ---------------------------------------------------------------------------

# Вектор В (независимые обзоры/замеры): сайты обзоров и лабораторных замеров —
# батарея/охлаждение для ноутбуков и смартфонов, замеры для наушников,
# охлаждение/TGP/чипы памяти для комплектующих.
SHOP_REVIEW_DOMAINS = ("notebookcheck.net", "rtings.com", "ixbt.com", "3dnews.ru")
# Естественные названия сайтов-обзоров для Вектора В: цепочка операторов
# ``site:`` даёт движкам ноль результатов, а слова — наоборот, выдают обзоры.
SHOP_REVIEW_NAMES = ("Notebookcheck", "RTINGS", "iXBT", "3DNews")

# Определение категории по тексту запроса (включая подсказки-бренды): нужно для
# Вектора Б (категорийное слово вместо дорогого бренда) и Вектора В (тема замеров).
_SHOP_CATEGORY_RULES: tuple[tuple[str, str], ...] = (
    (
        r"ноутбук\w*|ультрабук\w*|notebook|laptop|macbook|zenbook|vivobook|"
        r"ideapad|legion|predator|nitro|swift|matebook|magicbook|thrufinder",
        "laptop",
    ),
    (
        r"смартфон\w*|мобильн\w*\s+телефон\w*|iphone|galaxy|pixel\s*\d|redmi|"
        r"poco|realme|oneplus|xiaomi|tecno|infinix|nokia|honor",
        "phone",
    ),
    (
        r"наушник\w*|гарнитур\w*|earbud\w*|headphone\w*|headset|airpods|\btws\b",
        "audio",
    ),
    (r"телевизор\w*|smart\s*tv|\boled\b|\bqled\b", "tv"),
    (r"планшет\w*|\bipad\b", "tablet"),
    (
        r"видеокарт\w*|geforce|\brtx\s*\d|\bgtx\s*\d|radeon|процессор\w*|\bcpu\b|"
        r"ryzen|core\s*i[3579]|материнск\w*|motherboard|оперативн\w*\s+память|"
        r"\bram\b|\bddr[45]\b|\bssd\b|накопител\w*|жёсткий\s+диск|\bhdd\b|"
        r"монитор\w*|блок\s+питания",
        "component",
    ),
    (r"playstation|\bps[45]\b|\bxbox\b|nintendo\s+switch", "console"),
)

# Категорийное слово для Вектора Б / План Б (поиск аналогов БЕЗ бренда).
_SHOP_CATEGORY_WORDS = {
    "laptop": "ноутбук",
    "phone": "смартфон",
    "audio": "наушники",
    "tv": "телевизор",
    "tablet": "планшет",
    "component": "комплектующие",
    "console": "игровая консоль",
}

# Тема Вектора В по категории: что именно ищут в обзорах/замерах.
_SHOP_REVIEW_THEMES = {
    "laptop": "обзор тест батарея охлаждение",
    "phone": "обзор тест батарея",
    "audio": "обзор замеры тест",
    "tv": "обзор тест",
    "tablet": "обзор тест батарея",
    "component": "тест охлаждение TGP память чипы",
    "console": "обзор тест",
}

# Конструктивные характеристики: объёмы памяти, дюймы, частоты, ёмкость батареи.
_SHOP_SPEC_RE = re.compile(
    r"\b\d{2,5}\s*(?:гб|gb|тб|tb|мб|mb)\b"
    r"|\b\d{2,3}\s*(?:дюйм\w*|inch|см)\b"
    r"|\b\d{3,4}\s*(?:ггц|hz|mah|мач|вт|fps|кадр\w*)\b",
    re.IGNORECASE,
)
# Визуальные признаки: цвета и их англоязычные имена.
_SHOP_COLOR_RE = re.compile(
    r"\b(?:ч[ёе]рн\w*|бел\w*|сер\w*|син\w*|голуб\w*|красн\w*|зел[ёе]н\w*|"
    r"ж[ёе]лт\w*|оранж\w*|серебр\w*|золот\w*|фиолет\w*|розов\w*|коричнев\w*|"
    r"бежев\w*|графит\w*|титан\w*|space\s*black|midnight|starlight)\b",
    re.IGNORECASE,
)
# Покупательские глаголы и сервисные фразы — вычищаем из «точной модели».
# Границы слова (\b) + хвост \w* у глагольных основ: «купи» не должен цепляться
# внутрь «Купить»/«Купил» и оставлять обрубки («ть», «л») в названии модели.
_SHOP_CLEAN_RE = re.compile(
    r"(?:\b(?:где|куда)\s+(?:можно\s+)?(?:купить|приобрести|заказать|взять|найти)|"
    r"\b(?:хочу|хочется|ищем|ищу|надо|нужно|нужна|подбери|подобрать|посоветуй|"
    r"найди\w*|поищи\w*|закажи\w*|купи\w*|приобрести|заказать))|"
    r"\b(?:сколько\s+(?:будет\s+)?стоит|сколько\s+денег|по\s+какой\s+цене|"
    r"какая\s+цена|стоимост[ьи]|поч[ёе]м)",
    re.IGNORECASE,
)


def _shop_model_phrase(text: str) -> str:
    """Точное название товара: цитируемый фрагмент либо текст вопроса без
    покупательских глаголов и сервисных фраз («где купить», «сколько стоит»)."""
    raw = str(text or "")
    quoted = re.search(r"[«\"'“]([^»\"'”]{3,120})[»\"'”]", raw)
    body = quoted.group(1) if quoted else raw
    body = _SHOP_CLEAN_RE.sub(" ", body)
    body = re.sub(r"[?!,;:]+", " ", body)
    return " ".join(body.split())[:120]


def _shop_category(text: str) -> str:
    """Категория товара по тексту запроса (ноутбук/смартфон/… или "" )."""
    for pattern, category in _SHOP_CATEGORY_RULES:
        if re.search(pattern, str(text or ""), re.IGNORECASE):
            return category
    return ""


def _shop_specs(text: str) -> list[str]:
    """Конструктивные характеристики из текста: «512ГБ», «16 ГБ», «14 дюймов»…"""
    seen: list[str] = []
    for match in _SHOP_SPEC_RE.finditer(str(text or "")):
        token = " ".join(match.group(0).split()).lower()
        if token not in seen:
            seen.append(token)
    return seen


def _shop_colors(text: str) -> list[str]:
    """Визуальные признаки из текста: цвета («чёрный», «space black»…)."""
    seen: list[str] = []
    for match in _SHOP_COLOR_RE.finditer(str(text or "")):
        token = " ".join(match.group(0).split()).lower()
        if token not in seen:
            seen.append(token)
    return seen


def _shop_planner_source(question: str, extra_queries: list[str] | None) -> str:
    """Текст для извлечения модели/признаков: вопрос + первый запрос планировщика."""
    source = str(question or "")
    for extra in (extra_queries or []):
        if extra and str(extra).strip():
            source = f"{source} {extra}"
            break
    return source


def _shop_strip_city(text: str, city: str) -> str:
    """Убрать город из фразы модели: «в <город>», а также голый город на краю
    фразы. Город добавляется к запросу отдельно — иначе получается «MacBook …
    в Тольятти купить Тольятти site:…» с двойным городом (модель приписывает
    город к фразе и без предлога «в»). Регистр не важен; если после вычистки
    пусто — оставляем как было."""
    text = str(text or "")
    city_word = " ".join(str(city or "").split())[:40]
    if not city_word:
        return text
    escaped = re.escape(city_word)
    cleaned = re.sub(
        r"\s+в\s+" + escaped + r"(?=\s|$)", " ", text, count=1, flags=re.IGNORECASE
    )
    cleaned = re.sub(
        r"^\s*" + escaped + r"\s+", " ", cleaned, count=1, flags=re.IGNORECASE
    )
    cleaned = re.sub(
        r"\s+" + escaped + r"\s*$", " ", cleaned, count=1, flags=re.IGNORECASE
    )
    cleaned = cleaned.strip()
    return cleaned or text.strip()


def _shop_site_clause(scope: str) -> str:
    """Один оператор ``site:`` по топ-домену фильтра площадок (scope).

    Цепочка из всех доменов scope (8 операторов при «Везде») заставляет
    движки SearXNG отдавать ноль результатов или мусор; один оператор —
    наоборот, стабильно даёт товарные страницы (проверено эмпирически).
    Для широкого охвата есть Вектор B с естественными названиями площадок."""
    from .services import searxng_crawl

    domains = searxng_crawl.shop_scope_domains(scope)
    return f"site:{domains[0]}" if domains else ""


def _shop_url_domain(url: str) -> str:
    """Чистый домен без «www.» и порта: ``dns-shop.ru``, ``market.yandex.ru``."""
    host = urlparse(str(url or "")).netloc.lower()
    host = host.rsplit("@", 1)[-1].split(":", 1)[0]
    return host[4:] if host.startswith("www.") else host


def plan_shopping_queries(
    question: str,
    *,
    scope: str,
    city: str = "",
    extra_queries: list[str] | None = None,
) -> dict[str, list[str]]:
    """Планировщик «Вайб-шопинга» (Этап 2): пакет запросов из трёх векторов.

    Компактные запросы: цепочки операторов ``site:`` заставляют движки SearXNG
    отдавать ноль результатов, поэтому вместо них — естественные названия
    площадок («DNS Ситилинк») и не более одного ``site:`` на запрос.

    * ``exact`` (A) — 2 запроса точной модели: A1 — с городом/ПВЗ ``city`` и
      естественными названиями площадок (без ``site:``); A2 — с единственным
      ``site:``-оператором топ-домена ``scope``;
    * ``vibe`` (B) — 1–2 запроса по конструктивным/визуальным признакам БЕЗ
      дорогого бренда (категорийное слово + характеристики + цвет) +
      естественные названия площадок;
    * ``reviews`` (C) — 1 запрос независимых обзоров/замеров (естественные
      имена Notebookcheck / RTINGS / iXBT / 3DNews: батарея, охлаждение, TGP,
      чипы памяти — по категории); пустой список, если категория неизвестна.

    ``extra_queries`` (запросы основного планировщика) — запасной источник
    названия модели и признаков, если в вопросе только «купи». Возвращает
    ``{"exact": [...], "vibe": [...], "reviews": [...]}``."""
    source = _shop_planner_source(question, extra_queries)
    model = _shop_model_phrase(question) or _shop_model_phrase(source)
    package: dict[str, list[str]] = {"exact": [], "vibe": [], "reviews": []}
    if not model:
        return package
    from .services import searxng_crawl

    sites = _shop_site_clause(scope)
    natural = " ".join(searxng_crawl.shop_scope_natural_names(scope))
    city_word = " ".join(str(city or "").split())[:40]
    # Город из фразы модели убираем: в запросах он добавляется отдельно.
    a_model = (_shop_strip_city(model, city) or model)[:100]

    # Вектор A1: точная модель + город + естественные названия площадок.
    package["exact"].append(
        " ".join(p for p in (a_model, "купить", city_word, natural) if p)
    )
    # Вектор A2: та же модель с единственным site:-оператором топ-домена.
    package["exact"].append(" ".join(p for p in (a_model, "цена", sites) if p))

    # Вектор B: категория + характеристики/цвет без бренда + естественные
    # названия площадок (город — только в A1 и Плане Б, здесь не нужен).
    category = _shop_category(source)
    category_word = _SHOP_CATEGORY_WORDS.get(category, "")
    if category_word:
        specs = _shop_specs(source)[:4]
        colors = _shop_colors(source)[:2]
        package["vibe"].append(
            " ".join(p for p in (category_word, *specs, "купить", natural) if p)
        )
        if colors:
            package["vibe"].append(
                " ".join(
                    p for p in (category_word, *specs, *colors, "купить", natural) if p
                )
            )

    # Вектор В: независимые обзоры/замеры — естественные имена лабораторий.
    theme = _SHOP_REVIEW_THEMES.get(category, "")
    if theme:
        package["reviews"].append(
            f"{a_model} {theme} " + " ".join(SHOP_REVIEW_NAMES)
        )
    return package


def plan_backup_queries(
    question: str,
    *,
    scope: str,
    city: str = "",
    extra_queries: list[str] | None = None,
) -> list[str]:
    """План Б «Нет в наличии» (Этап 2): дополнительные запросы СТРОГО в ``scope``
    (для ``retail`` маркетплейсы исключены — домены берутся из того же
    ``shop_scope_domains(scope)``).

    Соседние конфигурации той же линейки: SSD/ОЗУ на шаг выше (исходный объём в
    фразе модели заменяется соседним, чтобы не смешивать два объёма в одном
    запросе), иначе цвет (пропускается, если цвет уже во фразе модели); плюс
    2 запроса-аналога (категория + характеристики без бренда). Пустой список,
    если извлекать нечего (нет ни модели, ни категории)."""
    source = _shop_planner_source(question, extra_queries)
    raw_model = _shop_model_phrase(question) or _shop_model_phrase(source)
    # Город из фразы модели убираем: к запросам Плана Б он добавляется отдельно.
    model = (_shop_strip_city(raw_model, city) or raw_model)[:100]
    sites = _shop_site_clause(scope)
    city_word = " ".join(str(city or "").split())[:40]
    queries: list[str] = []

    # Соседние конфигурации той же линейки: SSD/ОЗУ на шаг выше, иначе цвет.
    # Оригинальный объём в фразе модели ЗАМЕНЯЕТСЯ соседним (а не дописывается),
    # чтобы запрос не содержал сразу два объёма («…256ГБ… 512ГБ…»).
    if model:
        storage_alt, storage_token = _shop_storage_alt(source)
        ram_alt, ram_token = _shop_ram_alt(source)
        if storage_alt:
            queries.append(
                " ".join(
                    p
                    for p in (_shop_swap_spec(model, storage_token, storage_alt), "купить", city_word)
                    if p
                )
                + " " + sites
            )
        if ram_alt:
            queries.append(
                " ".join(
                    p
                    for p in (_shop_swap_spec(model, ram_token, ram_alt), "купить", city_word)
                    if p
                )
                + " " + sites
            )
        if not storage_alt and not ram_alt:
            colors = _shop_colors(source)
            # Цвет уже во фразе модели — запрос ничего не добавит, пропускаем.
            if colors and colors[0].lower() not in model.lower():
                queries.append(
                    " ".join(p for p in (model, colors[0], "купить", city_word) if p)
                    + " " + sites
                )

    # 2 прямых аналога: категория + характеристики/цвет, строго тот же scope.
    category_word = _SHOP_CATEGORY_WORDS.get(_shop_category(source), "")
    if category_word:
        specs = _shop_specs(source)[:4]
        colors = _shop_colors(source)[:1]
        queries.append(
            " ".join(p for p in (category_word, *specs, "аналог") if p) + " " + sites
        )
        queries.append(
            " ".join(
                p for p in (category_word, *specs, *colors, "альтернатива") if p
            )
            + " " + sites
        )
    return queries


def _shop_storage_alt(text: str) -> tuple[str, str]:
    """Следующий шаг SSD/HDD: 256ГБ→512ГБ, 512ГБ→1ТБ, 1ТБ→2ТБ.

    Возвращает пару ``(alt, token)``, где ``token`` — исходный объём в тексте
    («256 ГБ») для замены на соседний шаг в запросе Плана Б; при отсутствии
    шага — ``("", "")``."""
    tb = re.search(r"\b(\d{1,2})\s*(?:тб|tb)\b", str(text or ""), re.IGNORECASE)
    if tb:
        alt = {1: "2ТБ", 2: "4ТБ"}.get(int(tb.group(1)), "")
        return (alt, tb.group(0)) if alt else ("", "")
    gb = re.search(r"\b(\d{3,4})\s*(?:гб|gb)\b", str(text or ""), re.IGNORECASE)
    if gb:
        alt = {128: "256ГБ", 256: "512ГБ", 512: "1ТБ", 1024: "2ТБ"}.get(int(gb.group(1)), "")
        return (alt, gb.group(0)) if alt else ("", "")
    return "", ""


def _shop_ram_alt(text: str) -> tuple[str, str]:
    """ОЗУ на шаг выше: 8→16ГБ, 16→32ГБ, 24/32→64ГБ.

    Пара ``(alt, token)``: ``token`` — исходный объём ОЗУ в тексте для замены;
    при отсутствии шага — ``("", "")``."""
    best: tuple[int, str] | None = None
    for match in re.finditer(r"\b(\d{1,3})\s*(?:гб|gb)\b", str(text or ""), re.IGNORECASE):
        value = int(match.group(1))
        if value < 100:  # ОЗУ, а не накопитель
            if best is None or value > best[0]:
                best = (value, match.group(0))
    if best is None:
        return "", ""
    alt = {8: "16ГБ", 12: "16ГБ", 16: "32ГБ", 24: "32ГБ", 32: "64ГБ", 48: "64ГБ", 64: "128ГБ"}.get(
        best[0], ""
    )
    return (alt, best[1]) if alt else ("", "")


def _shop_swap_spec(model: str, token: str, alt: str) -> str:
    """Заменить исходный объём в фразе модели на соседний шаг: «…256ГБ…» →
    «…512ГБ…». Если токена во фразе нет (объём был только в доп. запросе) —
    дописать ``alt`` в конец; регистр и лишние пробелы не важны."""
    text = " ".join(str(model or "").split())
    if token:
        idx = text.lower().find(token.lower())
        if idx >= 0:
            text = f"{text[:idx]} {alt} {text[idx + len(token):]}"
        elif text:
            text = f"{text} {alt}"
    return " ".join(text.split())


def _shop_card_score(card: dict[str, Any]) -> int:
    """Приоритет карточки витрины: фото + цена + наличие.

    «Нет в наличии» (``inStock == False``) уходит вниз списка — покупателю
    сначала видны доступные товары. Сортировка устойчивая: при равном приоритете
    сохраняется порядок поиска (вектор A раньше B)."""
    score = 0
    if str(card.get("image") or "").strip():
        score += 2
    price = card.get("price")
    if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
        score += 1
    in_stock = card.get("inStock")
    if in_stock is True:
        score += 1
    elif in_stock is False:
        score -= 1
    return score


def shopping_showcase_active(
    settings: dict[str, Any] | None,
    question: str,
    queries: list[str] | None = None,
) -> bool:
    """Витрина «Вайб-шопинг» активна для этого запроса?

    True при провайдере локального стека ``searxng_crawl`` и режиме ``on``,
    либо ``auto`` с покупко-продажным запросом (``wants_shopping``). Режим
    ``off`` всегда False: товарный поиск и витрина не запускаются даже при
    включённом Веб-поиске."""
    settings = settings or load_settings()
    provider = str(settings.get("searchProvider") or DEFAULT_SEARCH_PROVIDER).strip().lower()
    if provider != "searxng_crawl":
        return False
    mode = str(settings.get("vibeShoppingMode") or DEFAULT_SHOP_MODE).strip().lower()
    if mode not in SHOP_MODES:
        mode = DEFAULT_SHOP_MODE
    if mode == "off":
        return False
    if mode == "auto" and not any(
        wants_shopping(q) for q in [question, *(queries or [])] if q
    ):
        return False
    return True


async def collect_review_sources(
    question: str,
    *,
    settings: dict[str, Any] | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Вектор В (Этап 2): независимые обзоры/замеры товара.

    Один запрос SearXNG по сайтам обзоров (Notebookcheck / RTINGS / iXBT /
    3DNews — батарея, охлаждение, TGP, чипы памяти — в зависимости от
    категории). Результаты нормализуются в формат источника
    ``{url, title, snippet, domain}`` и добавляются к источникам поиска:
    модель цитирует независимые замеры в ответе. Best-effort: витрина выкл
    (``off``/чужой провайдер/не shopping-запрос), категория неизвестна, стек
    недоступен или сбой запроса — пустой список."""
    settings = settings or load_settings()
    if not shopping_showcase_active(settings, question):
        return []
    scope = str(settings.get("shopScope") or DEFAULT_SHOP_SCOPE).strip().lower()
    if scope not in SHOP_SCOPES:
        scope = DEFAULT_SHOP_SCOPE
    package = plan_shopping_queries(question, scope=scope)
    review_query = next((q for q in package.get("reviews") or [] if q.strip()), "")
    if not review_query:
        return []
    from .services import searxng_crawl

    try:
        raw = await searxng_crawl.searxng_search_with_fallback(
            review_query, limit=max(2, int(limit)) + 2, domains=SHOP_REVIEW_DOMAINS
        )
    except Exception as exc:
        logger.debug("Вайб-шопинг: поиск обзоров не ответил: %s", exc)
        return []
    sources: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        url = str(item.get("url") or "").strip()
        if not url or url in seen:
            continue
        domain = _shop_url_domain(url)
        if not any(domain == allowed or domain.endswith("." + allowed) for allowed in SHOP_REVIEW_DOMAINS):
            continue
        seen.add(url)
        sources.append(
            {
                "url": url,
                "title": str(item.get("title") or domain)[:200],
                "snippet": str(item.get("snippet") or "")[:600],
                "domain": domain,
            }
        )
        if len(sources) >= limit:
            break
    return sources


async def extend_sources_with_reviews(
    sources: list[dict[str, Any]],
    question: str,
    *,
    settings: dict[str, Any] | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Добавить результаты Вектора В (независимые обзоры/замеры) к источникам
    поиска с дедупликацией по URL (без дублей уже найденных страниц)."""
    reviews = await collect_review_sources(question, settings=settings, limit=limit)
    if not reviews:
        return sources
    known = {str(s.get("url") or "") for s in sources}
    return sources + [r for r in reviews if r["url"] not in known]


# ---------------------------------------------------------------------------
# Вайб-шопинг (Этап 3): предупреждения карточек (продавец/отзывы) + блок
# инженерного анализа товаров для контекста финального ответа
# ---------------------------------------------------------------------------

# Точные строки по ТЗ: бейдж на карточке фронтенда и строка в ответе модели.
SHOP_REVIEW_MISMATCH_WARNING = (
    "⚠️ Внимание: отзывы могут относиться к другой карточке "
    "(даты/описание не совпадают)"
)
SHOP_THIRD_PARTY_WARNING = "⚠️ Сторонний продавец: проверьте гарантию и условия возврата"

# Канонические группы цветов для детектора «подменённой карточки»: префикс →
# группа. Группировка грубая намеренно: синонимы («чёрный»/«black»/«midnight»)
# не должны считаться расхождением цвета. Префиксы ищутся с границей слова.
_SHOP_COLOR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("черн", "черный"), ("black", "черный"), ("midnight", "черный"),
    ("бел", "белый"), ("white", "белый"), ("starlight", "белый"),
    ("сер", "серый"), ("silver", "серый"), ("серебр", "серый"),
    ("графит", "серый"), ("титан", "серый"), ("gray", "серый"), ("grey", "серый"),
    ("син", "синий"), ("blue", "синий"),
    ("голуб", "голубой"),
    ("красн", "красный"), ("red", "красный"),
    ("зел", "зеленый"), ("green", "зеленый"),
    ("жел", "желтый"), ("yellow", "желтый"),
    ("оранж", "оранжевый"), ("orange", "оранжевый"),
    ("фиолет", "фиолетовый"), ("purple", "фиолетовый"),
    ("розов", "розовый"), ("pink", "розовый"),
    ("коричнев", "коричневый"), ("brown", "коричневый"),
    ("беж", "бежевый"), ("beige", "бежевый"),
    ("золот", "золотой"), ("gold", "золотой"),
)
# Объём памяти/накопителя: «512ГБ», «1 ТБ» → гигабайты («1ТБ» — одна цифра;
# «Гб/с» — скорость сети, а не объём — отсечено lookahead'ом).
_SHOP_CAPACITY_RE = re.compile(
    r"\b(\d{1,5})\s*(тб|tb|гб|gb)\b(?!\s*/\s*с)", re.IGNORECASE
)
# Индекс модели: токен, содержащий И буквы, И цифры («SM-A525», «7800X3D»,
# «DDR5-6000», «IP68»); чистые числа («2024», «15») и чистые слова индексами
# не считаем — так детектор не шумит на годах и объёмах.
_SHOP_MODEL_CODE_RE = re.compile(
    r"\b(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9-]{2,15}\b"
)


def _shop_color_group(text: str) -> set[str]:
    """Канонические группы цветов текста: «чёрная»/«черный»/«black» → {«черный»}."""
    low = re.sub(r"ё", "е", str(text or "").lower())
    groups: set[str] = set()
    for prefix, group in _SHOP_COLOR_PREFIXES:
        if re.search(rf"(?:^|[^\w]){re.escape(prefix)}", low):
            groups.add(group)
    return groups


def _shop_capacities(text: str) -> set[int]:
    """Объёмы памяти/накопителей из текста в ГБ: «512ГБ» → {512}, «1ТБ» → {1000}."""
    result: set[int] = set()
    for match in _SHOP_CAPACITY_RE.finditer(str(text or "")):
        value = int(match.group(1))
        if match.group(2).lower() in ("тб", "tb"):
            value *= 1000
        if 1 <= value <= 8000:
            result.add(value)
    return result


def _shop_model_codes(text: str) -> set[str]:
    """Индексы модели из текста (токены «буквы+цифры»), в верхнем регистре."""
    return {match.group(0).upper() for match in _SHOP_MODEL_CODE_RE.finditer(str(text or ""))}


def _shop_card_warnings(card: dict[str, Any]) -> str:
    """Предупреждения о карточке товара — для бейджа фронтенда и контекста LLM.

    Строки склеиваются «\\n». Детекторы (best-effort):

    1. Сторонний продавец — бейдж «Сторонний продавец»: проверять гарантию.
    2. Подменённая карточка — текст отзыва противоречит заголовку: другая
       группа цвета, непересекающиеся объёмы памяти/накопителя, индекс модели,
       которого нет в заголовке. Даты отзывов против даты выхода модели не
       проверяем: офлайн нет надёжного источника даты выхода.

    Нет расхождений → пустая строка.
    """
    warnings: list[str] = []
    badge = str(card.get("seller_badge") or "").strip()
    if badge == "Сторонний продавец":
        warnings.append(SHOP_THIRD_PARTY_WARNING)

    title = str(card.get("title") or "")
    reviews = card.get("reviews_sample")
    if title.strip() and isinstance(reviews, list) and reviews:
        title_colors = _shop_color_group(title)
        title_caps = _shop_capacities(title)
        title_codes = _shop_model_codes(title)
        mismatch = False
        for review in reviews[:5]:
            if not isinstance(review, dict):
                continue
            text = str(review.get("text") or "")
            if not text.strip():
                continue
            review_colors = _shop_color_group(text)
            if title_colors and review_colors and not title_colors & review_colors:
                mismatch = True
            review_caps = _shop_capacities(text)
            if title_caps and review_caps and not title_caps & review_caps:
                mismatch = True
            review_codes = _shop_model_codes(text)
            if title_codes and review_codes and not title_codes & review_codes:
                mismatch = True
            if mismatch:
                break
        if mismatch:
            warnings.append(SHOP_REVIEW_MISMATCH_WARNING)
    return "\n".join(warnings)


def _product_card_to_frontend(url: str, card: dict[str, Any]) -> dict[str, Any]:
    """Карточка экстрактора (snake_case) → camelCase для фронтенда.

    Пустые поля не добавляем: фронт рисует только заполненные строки.
    Этап 3: плюс ``specs`` (таблица характеристик со страницы) и ``warning``
    (детектор продавца/подменённых отзывов — бейдж на карточке).
    """
    result: dict[str, Any] = {
        "title": str(card.get("title") or "").strip()[:200],
        "url": str(card.get("url") or url).strip(),
    }
    marketplace = str(card.get("marketplace") or "").strip()
    if marketplace:
        result["marketplace"] = marketplace
    price = card.get("price")
    if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
        result["price"] = round(float(price), 2)
    image = str(card.get("image") or "").strip()
    if image:
        result["image"] = image
    seller_name = str(card.get("seller_name") or "").strip()
    if seller_name:
        result["sellerName"] = seller_name[:120]
    seller_badge = str(card.get("seller_badge") or "").strip()
    if seller_badge:
        result["sellerBadge"] = seller_badge
    rating = card.get("rating")
    if isinstance(rating, (int, float)) and not isinstance(rating, bool) and rating > 0:
        result["rating"] = round(float(rating), 1)
    reviews_count = card.get("reviews_count")
    if isinstance(reviews_count, int) and not isinstance(reviews_count, bool) and reviews_count > 0:
        result["reviewsCount"] = reviews_count
    in_stock = card.get("in_stock")
    if isinstance(in_stock, bool):
        result["inStock"] = in_stock
    delivery_info = str(card.get("delivery_info") or "").strip()
    if delivery_info:
        result["deliveryInfo"] = delivery_info[:200]
    reviews_sample = card.get("reviews_sample")
    if isinstance(reviews_sample, list) and reviews_sample:
        result["reviewsSample"] = reviews_sample[:5]
    specs = card.get("specs")
    if isinstance(specs, list) and specs:
        result["specs"] = [
            {
                "name": str(item.get("name") or "").strip()[:60],
                "value": str(item.get("value") or "").strip()[:160],
            }
            for item in specs[:15]
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
    warning = _shop_card_warnings(card)
    if warning:
        result["warning"] = warning
    return result


async def collect_product_cards(
    question: str,
    queries: list[str],
    *,
    settings: dict[str, Any] | None = None,
    deep: bool = False,
) -> dict[str, Any]:
    """Витрина товаров: карточки продуктов над ответом модели («Вайб-шопинг»).

    Этап 2 — двухвекторный планировщик (``plan_shopping_queries``): Вектор A —
    2 запроса точной модели СТРОГО по доменам ``shopScope`` (первый — с городом
    ``shopCity``), Вектор Б — 1–2 запроса по конструктивным/визуальным признакам
    без дорогого бренда. Кандидаты всех векторов обходятся через Crawl4AI
    параллельно, карточки извлекаются ``extract_product_card`` и сортируются
    по приоритету (фото + цена + наличие).

    План Б «Нет в наличии»: в режиме ``deep`` (Deep Research) либо когда у ВСЕХ
    карточек точной модели ``in_stock == False`` — дополнительные запросы по
    соседним конфигурациям той же линейки (SSD/ОЗУ/цвет) и прямым аналогам
    СТРОГО в том же ``scope`` (``plan_backup_queries``); их карточки добавляются
    в конец витрины, под них резервируются слоты (``SHOP_BACKUP_KEEP``).

    Если хоть одна страница упёрлась в капчу/антибот — ``captcha_required``
    (фронт покажет кнопку «открыть профиль браузера»). Возвращает
    ``{"products": [...], "captcha_required": bool}``; при отказе, чужом
    провайдере, режиме ``off`` или не-покупковом запросе — пустой результат
    (витрина не ломает основной поиск)."""
    empty: dict[str, Any] = {"products": [], "captcha_required": False}
    settings = settings or load_settings()
    if not shopping_showcase_active(settings, question, queries):
        return empty
    scope = str(settings.get("shopScope") or DEFAULT_SHOP_SCOPE).strip().lower()
    if scope not in SHOP_SCOPES:
        scope = DEFAULT_SHOP_SCOPE
    city = str(settings.get("shopCity") or DEFAULT_SHOP_CITY).strip()
    from .services import searxng_crawl

    try:
        stack = await searxng_crawl.ensure_search_stack(wait_ready_seconds=10.0)
        if not stack.get("searxng"):
            return empty
    except Exception as exc:
        logger.debug("Вайб-шопинг: стек SearXNG недоступен: %s", exc)
        return empty

    # Планировщик (Этап 2): Вектор A (точная модель) + Вектор Б (признаки).
    package = plan_shopping_queries(
        question, scope=scope, city=city, extra_queries=queries
    )
    shop_queries = (package["exact"] + package["vibe"])[:SHOP_PLANNER_QUERIES_LIMIT]
    if not shop_queries:
        return empty

    async def _search(query: str) -> list[dict[str, Any]]:
        try:
            # Повтор без site:-операторов, если выдача пуста или вне scope —
            # «витрина никогда не отдаёт 0 при живом интернете».
            return await searxng_crawl.searxng_search_with_fallback(
                query, limit=SHOP_CANDIDATE_LIMIT, domains=searxng_crawl.shop_scope_domains(scope)
            )
        except Exception as exc:
            logger.debug("Вайб-шопинг: поиск «%.60s» не ответил: %s", query, exc)
            return []

    async def _fetch(url: str) -> dict[str, Any] | None:
        # Обход страницы параллельно с таймаутом (best-effort: сбой = пропуск).
        try:
            return await asyncio.wait_for(
                searxng_crawl.crawl4ai_fetch(url), timeout=SHOP_FETCH_TIMEOUT
            )
        except Exception:
            return None

    async def _crawl_cards(urls: list[str]) -> tuple[list[dict[str, Any]], bool]:
        """URL → карточки фронтенда, отсортированные по приоритету
        (фото + цена + наличие; «нет в наличии» уходит вниз)."""
        pages = await asyncio.gather(*(_fetch(url) for url in urls))
        cards: list[dict[str, Any]] = []
        captcha_required = False
        for url, page in zip(urls, pages):
            if page is None:
                continue
            if page.get("captcha"):
                captcha_required = True
                continue
            card = searxng_crawl.extract_product_card(
                url,
                markdown=str(page.get("markdown") or ""),
                html=str(page.get("html") or ""),
                media=list(page.get("images") or []),
            )
            if not card:
                continue
            cards.append(_product_card_to_frontend(url, card))
        cards.sort(key=_shop_card_score, reverse=True)
        return cards, captcha_required

    def _scope_candidates(
        items_per_query: list[list[dict[str, Any]]], cap: int, seen: set[str]
    ) -> list[str]:
        """URL-кандидаты в порядке векторов (A → Б): дедуп, фильтр площадок."""
        candidates: list[str] = []
        for items in items_per_query:
            for item in items:
                url = str(item.get("url") or "").strip()
                if not url or url in seen:
                    continue
                if not searxng_crawl.shop_matches_scope(url, scope):
                    continue
                seen.add(url)
                candidates.append(url)
                if len(candidates) >= cap:
                    return candidates
        return candidates

    seen_urls: set[str] = set()
    results = await asyncio.gather(*(_search(q) for q in shop_queries))
    candidates = _scope_candidates(results, SHOP_CANDIDATE_LIMIT, seen_urls)
    if not candidates:
        return empty

    exact_cards, captcha_required = await _crawl_cards(candidates)

    # Триггер Плана Б: Deep Research или все карточки точной модели «нет в наличии».
    known_stock = [
        card for card in exact_cards if isinstance(card.get("inStock"), bool)
    ]
    out_of_stock = bool(known_stock) and all(
        card["inStock"] is False for card in known_stock
    )
    if not (deep or out_of_stock):
        return {
            "products": exact_cards[:SHOP_PRODUCTS_LIMIT],
            "captcha_required": captcha_required,
        }

    # План Б: соседние конфигурации линейки + прямые аналоги, СТРОГО в scope.
    backup_queries = plan_backup_queries(
        question, scope=scope, city=city, extra_queries=queries
    )
    products = exact_cards[: max(1, SHOP_PRODUCTS_LIMIT - SHOP_BACKUP_KEEP)]
    if backup_queries:
        backup_results = await asyncio.gather(
            *(_search(q) for q in backup_queries)
        )
        backup_candidates = _scope_candidates(
            backup_results, SHOP_BACKUP_CANDIDATE_LIMIT, seen_urls
        )
        if backup_candidates:
            backup_cards, backup_captcha = await _crawl_cards(backup_candidates)
            captcha_required = captcha_required or backup_captcha
            room = max(0, SHOP_PRODUCTS_LIMIT - len(products))
            products = products + backup_cards[:room]
    logger.info(
        "Вайб-шопинг: %d карточек (план_б=%s, captcha_required=%s)",
        len(products),
        bool(backup_queries),
        captcha_required,
    )
    return {"products": products, "captcha_required": captcha_required}


# ---------------------------------------------------------------------------
# Релевантные выдержки из полных страниц (trafilatura-текст из url_cache)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-zа-яё0-9]{3,}", re.IGNORECASE)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+|\n+")


def _query_terms(text: str) -> set[str]:
    return {m.group(0).lower() for m in _TOKEN_RE.finditer(text or "")}


GROUNDING_TITLE_MAX = 120


def _clean_title(value: str, max_len: int = GROUNDING_TITLE_MAX) -> str:
    """Заголовок источника в одну строку.

    Схлопывает переносы строк и повторные пробелы (чтобы заголовок одной страницы
    не растягивался на несколько строк и не склеивался с соседними источниками) и
    обрезает до ``max_len`` символов с многоточием.
    """
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= max_len:
        return text
    return text[:max_len].rstrip() + "…"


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


async def _fetch_page_capped(url: str) -> dict[str, Any]:
    """Скачивание страницы с жёстким таймаутом ``PAGE_TIMEOUT_SECONDS`` (6 с).

    Страница в пуле потоков может висеть сколько угодно — ждём только 6 секунд и
    отдаём пустой текст: поиск продолжится по snippet из выдачи.
    """
    try:
        page = await asyncio.wait_for(
            run_in_threadpool(fetch_url_page, url), timeout=PAGE_TIMEOUT_SECONDS
        )
        return page if isinstance(page, dict) else {}
    except asyncio.TimeoutError:
        return {"url": url, "text": "", "error": f"Страница не ответила за {PAGE_TIMEOUT_SECONDS:g} с"}
    except Exception as exc:
        return {"url": url, "text": "", "error": f"Ошибка загрузки страницы: {exc.__class__.__name__}"}


# Медиа-хосты: у их страниц нет читаемого текста для trafilatura, зато meta-теги
# и стартовый JSON дают канал, дату и описание ролика — выкапываем их всегда.
_META_HOSTS = ("youtube.com", "youtu.be", "tiktok.com")


async def _fetch_media_meta(url: str) -> dict[str, str]:
    """Метаданные страницы (автор/канал, дата, описание) для медиа-хостов.

    Быстрый httpx без браузера (``searxng_crawl.fetch_page_meta``) с коротким
    таймаутом; для прочих хостов и при любом сбое — ``{}``: метаданные
    best-effort и сам поиск не затрагивают.
    """
    domain = urlparse(url).netloc.lower()
    if not any(domain == host or domain.endswith("." + host) for host in _META_HOSTS):
        return {}
    try:
        from .services import searxng_crawl

        return await asyncio.wait_for(
            searxng_crawl.fetch_page_meta(url), timeout=PAGE_TIMEOUT_SECONDS + 2.0
        )
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Приоритет ссылок при отборе результатов: конкретный ролик/пост выше главной
# канала/профиля (Deep Research ищет именно прямой URL на видео/пост)
# ---------------------------------------------------------------------------

# Прямая ссылка на конкретный ролик/пост: YouTube watch/Shorts, TikTok video,
# X/Twitter status, Facebook posts — такой URL и есть ответ, а не зацепка.
_DIRECT_LINK_RE = re.compile(r"/(?:watch\?v=|shorts/|video/|status/|posts/)", re.IGNORECASE)
# Главная канала/профиля (youtube.com/@nick, tiktok.com/@nick, /channel/…, /c/…,
# /user/…): главная канала ≠ ответ — такой URL уходит на последний приоритет.
_PROFILE_LINK_RE = re.compile(r"^/(?:@|channel/|c/|user/|u/)", re.IGNORECASE)


def _link_priority(url: str) -> int:
    """2 — прямая ссылка на конкретное видео/пост; 1 — обычная страница;
    0 — главная канала/профиля (``/@nick``, ``/channel/…``).

    Сортировка при отборе выдачи устойчива (stable sort): внутри одного уровня
    сохраняется исходный порядок round-robin по запросам.
    """
    parsed = urlparse(str(url or ""))
    path = parsed.path or ""
    haystack = f"{path}?{parsed.query}" if parsed.query else path
    if _DIRECT_LINK_RE.search(haystack):
        return 2
    if _PROFILE_LINK_RE.match(path):
        return 0
    return 1


async def gather_search_context(
    question: str,
    queries: list[str],
    *,
    settings: dict[str, Any] | None = None,
    max_sources: int = MAX_SOURCES,
    snippet_tokens: int = MAX_SNIPPET_TOKENS,
    exclude_urls: set[str] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Поиск по всем запросам → топ уникальных URL → страницы через trafilatura
    → релевантные выдержки. Пустой список — если найти ничего не удалось.

    ``snippet_tokens`` — размер выдержки на источник (в Deep Research раунды 2+
    короче), ``exclude_urls`` — URL уже найденных источников (переходим на новые),
    ``diagnostics`` — куда складывается диагностика по каждому запросу.
    """
    settings = settings or load_settings()
    queries = [q.strip() for q in queries if q and q.strip()][:MAX_SEARCH_QUERIES]
    if not queries:
        return []

    query_diagnostics = [_new_diagnostics() for _ in queries]
    batches = await asyncio.gather(
        *(
            web_search(q, MAX_RESULTS_PER_QUERY, settings, diag)
            for q, diag in zip(queries, query_diagnostics)
        ),
        return_exceptions=True,
    )
    if isinstance(diagnostics, dict):
        diagnostics["queries"] = {q: d for q, d in zip(queries, query_diagnostics)}
        diagnostics.setdefault("attempts", [])
        for diag in query_diagnostics:
            diagnostics["attempts"].extend(diag.get("attempts") or [])
            if diag.get("used"):
                diagnostics["used"] = diag["used"]
    ok_batches = [b for b in batches if isinstance(b, list)]
    if not ok_batches:
        for batch in batches:
            if isinstance(batch, SearchError):
                if isinstance(diagnostics, dict) and not diagnostics.get("error"):
                    diagnostics["error"] = batch.message
                raise batch
        if isinstance(diagnostics, dict):
            diagnostics["error"] = "; ".join(
                d["error"] for d in query_diagnostics if d.get("error")
            )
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
    # Прямые ссылки на конкретные видео/посты (watch?v=, /shorts/, /video/,
    # /status/, /posts/) всплывают наверх, главные страницы каналов/профилей
    # (/«@nick» и /channel/…) — напоследок; порядок внутри уровня сохраняется.
    merged.sort(key=lambda item: _link_priority(item["url"]), reverse=True)
    top = merged[:max_sources]

    pages = await asyncio.gather(*(_fetch_page_capped(item["url"]) for item in top))
    # Канал/дата/описание для YouTube- и TikTok-ссылок: у таких страниц нет
    # читаемого текста, но meta-теги и стартовый JSON несут имя канала и суть
    # ролика — для двухсловных заголовков Shorts это единственный способ
    # понять, что перед моделью.
    page_metas = await asyncio.gather(*(_fetch_media_meta(item["url"]) for item in top))
    terms = _query_terms(question + " " + " ".join(queries))
    sources: list[dict[str, Any]] = []
    for item, page, page_meta in zip(top, pages, page_metas):
        page_dict = page if isinstance(page, dict) else {}
        page_text = str(page_dict.get("text") or "")
        if page_text:
            snippet = _best_snippet(page_text, terms, snippet_tokens)
        else:
            snippet = _trim_to_tokens(item["snippet"], min(250, snippet_tokens))
        if not snippet:
            # Ни текста страницы, ни сниппета выдачи — берём описание из meta
            # (YouTube/TikTok отдают его всегда).
            snippet = _trim_to_tokens(
                str(page_meta.get("description") or page_dict.get("description") or ""),
                min(250, snippet_tokens),
            )
        if not snippet:
            continue
        page_title = str(page_dict.get("title") or "")
        # YouTube-заголовок из oEmbed (fetch_page_meta) — третий эшелон: если
        # поисковик и trafilatura заголовок не дали, карточка не сваливается в домен.
        meta_title = str(page_meta.get("title") or "")
        domain = urlparse(item["url"]).netloc
        # Заголовок приводим к одной строке (без переносов) и обрезаем — иначе
        # длинные/многоуровневые <title> вылезают за карточку источника в UI.
        title = _clean_title(item["title"] or page_title or meta_title or domain)
        # Автор/канал и дата: выдача поисковика → страница → meta страницы.
        author = str(item.get("author") or page_dict.get("author") or page_meta.get("author") or "")
        published = str(
            item.get("publishedDate") or page_dict.get("publishedDate") or page_meta.get("publishedDate") or ""
        )
        source: dict[str, Any] = {
            "title": title,
            "url": item["url"],
            "domain": domain,
            "snippet": snippet,
            "tokens": count_tokens(snippet),
            "provider": str(item.get("provider") or ""),
        }
        if author.strip():
            source["author"] = author.strip()[:120]
        if published.strip():
            source["publishedDate"] = published.strip()[:40]
        sources.append(source)
    return sources


def build_search_block(sources: list[dict[str, Any]]) -> str:
    """Пронумерованные выдержки с метаданными (автор/канал, дата публикации)
    + жёсткая инструкция по ссылкам [1], [2]…"""
    if not sources:
        return ""
    parts: list[str] = [
        "Результаты веб-поиска (поиск выполнен перед твоим ответом). Пронумерованные выдержки:",
        "",
    ]
    for index, source in enumerate(sources, start=1):
        parts.append(f"[{index}] {source['title']} ({source['domain']}, {source['url']}):")
        author = str(source.get("author") or "").strip()
        if author:
            parts.append(f"Author/Channel: {author}")
        published = str(source.get("publishedDate") or "").strip()
        if published:
            parts.append(f"Published: {published}")
        parts.append(str(source["snippet"]))
        parts.append("")
    parts.append(
        "Инструкция по использованию поиска:\n"
        "- Опирайся на эти выдержки, а не на память: свежие факты, цены, версии ПО, "
        "законы и спорные утверждения — только по результатам поиска, не гадай.\n"
        "- Сверяй ключевые факты минимум по 2–3 источникам; при противоречиях между "
        "источниками явно укажи это.\n"
        "- Рядом с каждым утверждением, взятым из поиска, ставь компактную сноску "
        "вида [1], [2] прямо внутри абзаца (номера — как в выдержках выше).\n"
        "- Сопоставляй источники с тем, что спрашивает пользователь, по каналу/автору, "
        "описанию и дате публикации, а не только по точному совпадению слов в "
        "заголовке: ролик с двухсловным заголовком, но верным каналом и описанием — "
        "валидный источник, не отбрасывай его как «неподтверждённый».\n"
        "- Не будь параноиком насчёт вводных пользователя о его ПК (видеокарта, "
        "процессор, память, имя модели): если пользователь говорит, что у него "
        "Qwen4-35B-A3B на Basalt — верь ему, это его конфигурация; противоречие "
        "упоминай только если источник прямо опровергает пользователя.\n"
        "- Смотри по сторонам (Lateral Look): если среди источников нашлась смежная "
        "модификация, новинка линейки или вариация с иными характеристиками — добавь "
        "в конце ответа лаконичное полезное примечание об отличиях, не игнорируй находку.\n"
        "- Подбор товаров и техники (анти-ИИ, сверка карточек): НЕ выдумывай артикулы "
        "и ссылки маркетплейсов; давай точное название модели и готовые поисковые фразы "
        "для Ozon / Wildberries / DNS. Сверяй характеристики из названия модели с "
        "описанием карточки: если продавец ошибся (скрытый Wi-Fi, другая память, "
        "регион прошивки) — предупреди об этом. Опирайся на живые обзоры (iXBT, 4PDA, "
        "Reddit, YouTube), а не на нейросетевой спам карточек.\n"
        "- Режим «Диагност»: если пользователь спрашивает, как починить ошибку, баг, сбой "
        "ОС, драйвера или программы, но НЕ указал критически важные детали (версию "
        "ОС/дистрибутива, железо, текст ошибки, логи) — ЗАПРЕЩЕНО вываливать длинную "
        "простыню универсальных советов наугад. Вместо этого: (1) кратко назови 2–3 "
        "наиболее вероятные причины, подтверждённые найденными обсуждениями (форумы, "
        "GitHub Issues, Wiki), со сносками [1], [2]; (2) ОСТАНОВИСЬ и задай 3–4 точных "
        "диагностических вопроса — какие логи, вывод каких команд или какие версии "
        "прислать для точного решения (например: dmesg / journalctl, журнал событий "
        "Windows, dxdiag, версии драйверов и приложения). Полноценную инструкцию по "
        "починке давай только после ответов пользователя.\n"
        "- ЖЁСТКО ЗАПРЕЩЕНО добавлять в конце ответа разделы «Источники», «Ссылки», "
        "«Sources» или нумерованный список URL: карточки ссылок интерфейс рендерит сам "
        "по сноскам [N]. Никаких списков адресов в тексте ответа.\n"
        "- Если в выдержках ответа нет — честно скажи об этом, не выдумывай факты."
    )
    return "\n".join(parts).strip()


# ---------------------------------------------------------------------------
# Вайб-шопинг (Этап 3): богатый контекст карточек товаров + строгий протокол
# инженерного анализа для финального ответа
# ---------------------------------------------------------------------------


def build_shopping_block(
    products: list[dict[str, Any]],
    *,
    settings: dict[str, Any] | None = None,
) -> str:
    """Карточки «Вайб-шопинга» → текстовый контекст финального ответа (Этап 3).

    Из каждой карточки передаём модели: продавца и бейдж, наличие, доставку,
    рейтинг, число отзывов, выборку отзывов (дата + текст), таблицу
    характеристик (если извлечена) и предупреждение детектора (если есть).
    Плюс строгий протокол инженерного анализа: статус продавца, фильтр
    «Ритейл с гарантией», детектор подменённой карточки (точная строка),
    сверка индекса модели с описанием, ёмкость АКБ в Вт·ч, автономность только
    из независимых тестов, реальные параметры комплектующих и итоговая
    markdown-таблица вердикта со сносками [N].

    Пустой список товаров → ``""`` (блок не добавляем в контекст)."""
    items = [
        card
        for card in (products or [])
        if isinstance(card, dict)
        and (str(card.get("title") or "").strip() or str(card.get("url") or "").strip())
    ][:12]
    if not items:
        return ""
    settings = settings or {}
    scope = str(settings.get("shopScope") or DEFAULT_SHOP_SCOPE).strip().lower()
    if scope not in SHOP_SCOPES:
        scope = DEFAULT_SHOP_SCOPE
    city = str(settings.get("shopCity") or DEFAULT_SHOP_CITY).strip()

    parts: list[str] = [
        "Витрина «Вайб-шопинг»: карточки товаров, собранные с площадок/магазинов "
        "перед твоим ответом. Интерфейс рисует эти карточки над ответом — не "
        "дублируй в тексте ссылки и URL товаров, анализируй и сравни данные ниже.",
        "",
    ]
    for index, card in enumerate(items, start=1):
        title = str(card.get("title") or "").strip() or "(без названия)"
        marketplace = str(card.get("marketplace") or "").strip()
        parts.append(f"[Товар {index}] {title}" + (f" ({marketplace})" if marketplace else ""))
        facts: list[str] = []
        price = card.get("price")
        if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
            facts.append(f"цена: {price:,.0f} ₽".replace(",", " "))
        seller = str(card.get("sellerName") or "").strip()
        badge = str(card.get("sellerBadge") or "").strip()
        if seller or badge:
            facts.append("продавец: " + " / ".join(part for part in (seller, badge) if part))
        in_stock = card.get("inStock")
        if in_stock is True:
            facts.append("наличие: в наличии")
        elif in_stock is False:
            facts.append("наличие: НЕТ в наличии")
        delivery = str(card.get("deliveryInfo") or "").strip()
        if delivery:
            facts.append(f"доставка: {delivery}" + (f" (город: {city})" if city else ""))
        rating = card.get("rating")
        if isinstance(rating, (int, float)) and not isinstance(rating, bool) and rating > 0:
            count = card.get("reviewsCount")
            facts.append(
                f"рейтинг: {rating:.1f}"
                + (f" ({count} отзывов)" if isinstance(count, int) and not isinstance(count, bool) else "")
            )
        if facts:
            parts.append("; ".join(facts))
        # Выборка отзывов: даты и текст — сырьё для детектора подменённой карточки.
        reviews = card.get("reviewsSample")
        if isinstance(reviews, list) and reviews:
            parts.append("Отзывы (выборка):")
            for review in reviews[:5]:
                if not isinstance(review, dict):
                    continue
                bits: list[str] = []
                date = str(review.get("date") or "").strip()[:10]
                if date:
                    bits.append(date)
                stars = review.get("rating")
                if isinstance(stars, (int, float)) and not isinstance(stars, bool) and stars > 0:
                    bits.append(f"★{stars:.0f}")
                text = re.sub(r"\s+", " ", str(review.get("text") or "")).strip()[:220]
                if text:
                    bits.append(f"«{text}»")
                author = str(review.get("author") or "").strip()[:40]
                if author:
                    bits.append(f"— {author}")
                if bits:
                    parts.append("  - " + " ".join(bits))
        # Таблица характеристик со страницы (если извлечена).
        specs = card.get("specs")
        if isinstance(specs, list) and specs:
            spec_text = "; ".join(
                f"{str(spec.get('name') or '').strip()}: {str(spec.get('value') or '').strip()}"
                for spec in specs[:12]
                if isinstance(spec, dict) and str(spec.get("name") or "").strip()
            )
            if spec_text:
                parts.append(f"Характеристики с карточки: {spec_text}")
        warning = str(card.get("warning") or "").strip()
        if warning:
            parts.append(f"Предупреждение детектора: {warning}")
        parts.append("")

    # Строгий протокол инженерного анализа (нумерация автоматическая: правило
    # про ритейл добавляется только при scope=retail).
    rules: list[str] = [
        "Статус продавца у каждого товара укажи явно: бейдж «Офиц. магазин / "
        "Ритейл» или «Офиц. магазин» — официальная гарантия и возврат; "
        "«Сторонний продавец» (ИП/ООО на маркетплейсе) — предупреди, что нужно "
        "проверить гарантию, кто принимает возврат и есть ли официальная "
        "гарантия производителя.",
        "Сверка отзывов с карточкой (детектор подмены): если отзывы написаны о "
        "другой конфигурации (другой цвет, объём памяти, индекс модели) или их "
        "даты не совпадают с карточкой — выведи точную строку: "
        f"{SHOP_REVIEW_MISMATCH_WARNING} — и не опирайся на такие отзывы в вердикте.",
        "Сверяй индекс модели с описанием продавца: версия Wi-Fi/Bluetooth, "
        "стандарт и частота памяти (например, DDR5-6000 CL30), тип и частота "
        "матрицы (например, IPS 144 Гц), порты, регион/прошивка. Если описание "
        "противоречит индексу модели в названии — подсвети расхождение и "
        "предупреди о риске получить другую конфигурацию.",
        "Ёмкость АКБ указывай ВСЕГДА в ваттах на час: Вт·ч/Wh — основное "
        "значение, мА·ч/А·ч — только справочно в скобках (например, «5000 мА·ч "
        "(~19 Вт·ч)»). Сравнивай Вт·ч, а не мА·ч: при разных напряжениях мА·ч "
        "несравнимы.",
        "Автономность цитируй только из независимых тестов (Notebookcheck, "
        "RTINGS, iXBT, 3DNews — ищи их среди результатов веб-поиска выше, "
        "ссылайся сносками [N]); заявление продавца и паспортные данные "
        "производителя доказательством реальной автономности не являются.",
        "Для комплектующих (CPU, GPU, ОЗУ, SSD, БП) убирай маркетинг: сравни "
        "реальные параметры — частоты, первичные тайминги CL, TGP/TDP, тип "
        "матрицы, техпроцесс, объём кэша, ядра/потоки, а не ярлыки «игровой» / "
        "«топовый» / «ультра».",
    ]
    if scope == "retail":
        rules.append(
            "Фильтр «Ритейл с гарантией»: СТРОГО ЗАПРЕЩЕНО предлагать "
            "маркетплейсы (Wildberries, Ozon, Яндекс Маркет, Мегамаркет), даже "
            "если товара нет в наличии в ритейле — предлагай только магазины "
            "ритейла (DNS, Ситилинк, М.Видео, Эльдорадо, Рe:Store и т.п.) "
            "или честно скажи, что товара в ритейле нет."
        )
    rules.extend(
        [
            "Итог сравнения оформи markdown-таблицей с колонками:\n"
            "| Товар | Магазин и цена | Продавец и отзывы | Ключевые ТТХ "
            "(Вт·ч / тесты) | Вердикт |",
            "В колонках «Продавец и отзывы» и «Ключевые ТТХ» ставь кликабельные "
            "сноски [N] — номера независимых обзоров/тестов из результатов "
            "веб-поиска выше; не выдумывай [N] вне их диапазона. URL товаров в "
            "таблицу не дублируй — карточки рисует интерфейс.",
            "В колонке «Вердикт» — краткая оценка цена/качество по каждому "
            "товару: что брать, что пропустить и почему (одно ёмкое предложение).",
        ]
    )
    parts.append("Строгий протокол инженерного анализа товаров (вайб-шопинг активен):")
    parts.extend(f"{number}. {rule}" for number, rule in enumerate(rules, start=1))
    return "\n".join(parts).strip()


# ---------------------------------------------------------------------------
# Защита от двойных источников: пост-обработка вырезает дублирующий список
# URL в конце ответа, если модель всё-таки сгенерировал раздел «Источники»
# (build_search_block запрещает его жёстко, это — страховка)
# ---------------------------------------------------------------------------

_SOURCES_HEADING_RE = re.compile(
    r"^[ \t]{0,3}(?:#{1,6}[ \t]*)?\*{0,2}[ \t]*"
    r"(?:Источники|Ссылки|Sources|Links|References)[ \t]*:?[ \t]*\*{0,2}[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_SOURCE_LINE_RE = re.compile(
    r"https?://|www\.|\[\d+\]|^\d+[.)]\s|^[-*•]\s",
    re.IGNORECASE,
)


def _tail_looks_like_sources(tail: str) -> bool:
    """Текст после заголовка «Источники» — список ссылок, а не обычный текст?"""
    lines = [ln.strip() for ln in (tail or "").splitlines() if ln.strip()]
    if not lines:
        return True  # висячий заголовок тоже вырезаем
    marked = sum(1 for ln in lines if _SOURCE_LINE_RE.search(ln))
    return marked * 2 >= len(lines)


def strip_trailing_sources(text: str) -> str:
    """Вырезает дублирующий список источников в конце ответа модели.

    Страховка после пост-обработки: если модель написала в конце раздел
    «Источники» / «Ссылки» / «Sources» (инструкция ``build_search_block`` его
    запрещает — UI и так рендерит карточки ссылок по сноскам [N]), блок от
    заголовка удаляется, когда текст после заголовка действительно похож на
    список ссылок (URL, [N], нумерованные/маркированные пункты). Обычный
    связный текст после заголовка не трогаем.
    """
    text = text if isinstance(text, str) else ""
    if not text.strip():
        return text
    matches = list(_SOURCES_HEADING_RE.finditer(text))
    if not matches:
        return text
    match = matches[-1]
    if not _tail_looks_like_sources(text[match.end():]):
        return text
    return text[: match.start()].rstrip()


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
поисковых запроса (СТРОГО 3–4 ключевых слова-существительных, без глаголов-команд,
оценочных слов и общих хвостов «игры/стрим/характеристики/отзывы», без скобок
и слэшей) только по пробелам и нерешённым расхождениям; не повторяй уже
заданные запросы.

Правило «Детектив» (Follow the Lead) — ОБЯЗАТЕЛЬНО на шагах 2 и 3:
— Сверься с URL каждого источника: если найдена ГЛАВНАЯ страница канала/профиля
  автора (youtube.com/@…, tiktok.com/@…, github.com/…), но НЕ конкретный ролик/пост
  (youtube.com/watch?v=…, /shorts/…, tiktok.com/@…/video/…, github.com/<org>/<repo>
  с конкретным issue/release/post) — вопрос ещё НЕ закрыт: главная канала ≠ ответ.
— Тогда уточняющие запросы ОБЯЗАНО строй по найденному нику/каналу автора (бери
  ник ТОЧНО из URL или заголовка найденной страницы) и теме вопроса, ведя «след»
  автора по его кросс-платформенным соцсетям — TikTok, YouTube Shorts, Telegram,
  VK (где уместно — оператор площадки: site:tiktok.com, site:youtube.com,
  site:t.me, site:vk.com). Цель — ВЫЙТИ НА КОНКРЕТНЫЙ ролик/пост автора, а не
  повторно искать главную страницу канала.
— Если найден конкретный ролик/пост, но из фрагмента не ясна суть (двухсловный
  заголовок, пустое описание) — уточняющий запрос строй из точного названия +
  имени канала/автора + темы вопроса.
— Если среди источников есть элементы со сниппетом «Свежий … канала …»
  (свежая лента YouTube-канала — его последние видео/Shorts) — целевой ролик
  мог уже быть среди них: выбирай подходящий по теме, а если его нет — строй
  запрос из точного названия ближайшего и имени канала.

Ответь СТРОГО одним JSON-объектом без пояснений и без markdown:
{{"queries": ["уточняющий запрос 1"], "need_more": true или false, "contradictions": true или false, "reason": "1-2 коротких предложения: каких фактов не хватает и почему нужен новый раунд (или почему достаточно)"}}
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


def _decision_event(
    after_round: int, decision: str, reason: str, thought: str,
    need_more: bool = False, contradictions: bool = False,
) -> dict[str, Any]:
    """Отдельный шаг «анализ после раунда»: текст решения + мысли модели (для трассировки UI)."""
    return {
        "type": "decision",
        "afterRound": after_round,
        "decision": decision,
        "reason": reason,
        "thought": thought,
        "needMore": need_more,
        "contradictions": contradictions,
    }


async def plan_followup_queries(
    question: str,
    sources: list[dict[str, Any]],
    asked: list[str],
    *,
    base_url: str,
    api_key: str,
    model: str,
) -> tuple[list[str], bool, bool, str, str]:
    """Анализ найденного (лёгкое мышление модели):

    возвращает ``(уточняющие запросы, нужны ли ещё раунды, противоречия,
    текстовое обоснование reason, полный блок размышлений thought)``.
    """
    # В превью — домен, заголовок, ТОЧНЫЙ URL и метаданные (канал/автор, дата):
    # модель сопоставляет источники по каналу и дате, а правило «Детектив»
    # (Follow the Lead) различает по URL главную страницу канала
    # (youtube.com/@nick) и конкретный ролик (watch?v=… / /video/…).
    def _preview(index: int, source: dict[str, Any]) -> str:
        line = f"[{index}] {source['domain']} — {source['title']}"
        url = str(source.get("url") or "").strip()
        if url:
            line += f" [{url}]"
        author = str(source.get("author") or "").strip()
        if author:
            line += f" (канал/автор: {author})"
        published = str(source.get("publishedDate") or "").strip()
        if published:
            line += f", опубликовано: {published}"
        return f"{line}:\n{source['snippet'][:400]}"

    snippets = "\n\n".join(
        _preview(index, source) for index, source in enumerate(sources, start=1)
    )
    decision, thought = await _ask_llm_for_json_and_thought(
        base_url,
        api_key,
        model,
        _FOLLOWUP_PROMPT.format(
            question=question[:1500],
            asked="\n".join(f"- {q}" for q in asked),
            snippets=snippets[:9000],
        ),
        reasoning_effort="low",
        max_tokens=1600,
    )
    if not decision:
        return [], False, False, "", thought
    raw = decision.get("queries")
    queries = _clean_queries(raw if isinstance(raw, list) else [])
    return (
        _dedupe_fresh(queries, asked),
        bool(decision.get("need_more")),
        bool(decision.get("contradictions")),
        str(decision.get("reason") or "").strip()[:600],
        thought,
    )


# Уточняющие раунды (2–3) берут до 4–5 лучших URL с приоритетом прямых ссылок
# на видео/посты над главными страницами каналов (раньше — только 2–3).
SEARCH_DEEP_FOLLOWUP_SOURCES = 5
# Параллельный опрос SearXNG (categories=videos) для видео-тем: до
# DEEP_VIDEO_QUERY_LIMIT результатов на запрос и до DEEP_VIDEO_TOTAL_LIMIT
# прямых видеоссылок после дедупликации и приоритизации.
DEEP_VIDEO_QUERY_LIMIT = 3
DEEP_VIDEO_TOTAL_LIMIT = 5
# Свежая лента канала (Follow the Lead для YouTube): в конце обработки
# результатов каждого раунда (и в однопроходном Авто/Always), если среди
# источников есть страница канала (/ @nick, /channel/…), но нет прямого
# тематического видео — тянем последние видео/Shorts канала
# (fetch_youtube_channel_feed), совпавшие с вопросом элементы обогащаем
# oEmbed (до SEARCH_DEEP_OEMBED_CAP). Точное совпадение заголовка с
# ключевыми сущностями вопроса, подтверждённое oEmbed, досрочно завершает
# цикл раундов Deep Research (early exit).
SEARCH_DEEP_CHANNEL_FEED_LIMIT = 30
SEARCH_DEEP_CHANNEL_FEED_TIMEOUT = 30.0
SEARCH_DEEP_OEMBED_CAP = 6
SEARCH_DEEP_OEMBED_TIMEOUT = 8.0
# Минимум пересечений заголовка элемента ленты со словами вопроса для
# «точного совпадения» (early exit): не меньше половины округлённо вверх.
SEARCH_DEEP_FEED_EXACT_MIN_HITS = 2


async def _deep_videos_category_results(
    queries: list[str], settings: dict[str, Any], exclude_urls: set[str]
) -> list[dict[str, Any]]:
    """Опрос SearXNG в категории ``videos`` для уточняющего раунда (best-effort).

    Запускается ПАРАЛЛЕЛЬНО с обычным поиском раунда (вызывающая сторона):
    категория ``videos`` бьёт прямо по видеодвижкам YouTube/TikTok — там лежат
    прямые ссылки на ролики и Shorts, которые общая категория иногда не отдаёт.
    Возвращает нормализованные ``{title, url, snippet, provider[, author,
    publishedDate]}``, отсортированные по приоритету прямой ссылки (сначала
    ``/watch?v=``, ``/shorts/``, ``/video/``…). При чужом провайдере, недоступном
    стеке или таймауте — ``[]``: уточняющий раунд при этом не ломается.
    """
    provider = str(settings.get("searchProvider") or DEFAULT_SEARCH_PROVIDER).strip().lower()
    if provider != "searxng_crawl":
        return []  # категории есть только у локального стека SearXNG
    from .services import searxng_crawl

    try:
        stack = await searxng_crawl.ensure_search_stack(wait_ready_seconds=10.0)
        if not stack.get("searxng"):
            return []
    except Exception as exc:
        logger.debug("Deep Research videos: стек SearXNG недоступен: %s", exc)
        return []

    try:
        batches = await asyncio.wait_for(
            asyncio.gather(
                *(
                    searxng_crawl.searxng_search(
                        q, categories="videos", limit=DEEP_VIDEO_QUERY_LIMIT
                    )
                    for q in queries
                ),
                return_exceptions=True,
            ),
            timeout=SEARCH_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.debug("Deep Research videos: категория videos не ответила за бюджет поиска")
        return []
    raw = [entry for batch in batches if isinstance(batch, list) for entry in batch]
    fresh: list[dict[str, Any]] = []
    seen = set(exclude_urls)
    for item in _normalize_results(raw, "searxng_crawl"):
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        fresh.append(item)
    fresh.sort(key=lambda item: _link_priority(item["url"]), reverse=True)
    return fresh[:DEEP_VIDEO_TOTAL_LIMIT]


# ---------------------------------------------------------------------------
# Свежая лента YouTube-канала (Follow the Lead): «зайти внутрь» найденного канала
# ---------------------------------------------------------------------------

# Канонический корень YouTube-канала: /@nick, /channel/ID, /c/…, /user/…,
# /handle/… (хвостовые вкладки /videos, /shorts, /streams отбрасываются).
_YT_CHANNEL_ROOT_RE = re.compile(
    r"^https://(?:www\.|m\.|music\.)?youtube\.com/"
    r"(@[A-Za-z0-9._\-]+|channel/[A-Za-z0-9\-]+|c/[A-Za-z0-9._\-]+|"
    r"user/[A-Za-z0-9._\-]+|handle/[A-Za-z0-9._\-]+)",
    re.IGNORECASE,
)


def _youtube_channel_root(url: str) -> str:
    """Канонический корень YouTube-канала из URL источника или "".

    ``https://www.youtube.com/@xQc/videos`` → ``https://www.youtube.com/@xQc``;
    watch/shorts-ссылки и не-YT URL → "" (лента канала им не нужна)."""
    match = _YT_CHANNEL_ROOT_RE.match(str(url or "").strip())
    if not match:
        return ""
    return f"https://www.youtube.com/{match.group(1)}"


def _topic_video_terms(question: str) -> set[str]:
    """Слова темы вопроса для сопоставления заголовков ленты канала с запросом
    (без служебных слов, только значимые токены ≥3 символов)."""
    terms = _query_terms(question)
    # Служебные слова не участвуют в сопоставлении заголовков.
    terms -= {
        "найди", "поищи", "ищи", "посмотри", "проверь", "какой", "какая",
        "какие", "когда", "где", "что", "как", "почему", "зачем", "это",
        "эти", "для", "или", "the", "and", "for", "what", "when",
        "where", "who", "why", "how",
    }
    return terms


def _feed_title_matches_question(title: str, terms: set[str]) -> bool:
    """Точное совпадение заголовка элемента ленты с ключевыми сущностями вопроса?

    Заголовок должен покрыть не меньше половины (округлённо вверх) значимых
    слов вопроса, но минимум ``SEARCH_DEEP_FEED_EXACT_MIN_HITS`` слов — одно
    случайное совпадение (например, только ник канала) точным не считается."""
    if not terms:
        return False
    overlap = terms & _query_terms(title)
    needed = min(
        len(terms),
        max(SEARCH_DEEP_FEED_EXACT_MIN_HITS, (len(terms) + 1) // 2),
    )
    return len(overlap) >= needed


def _youtube_channel_roots(sources: list[dict[str, Any]]) -> list[str]:
    """Все корни YouTube-каналов среди источников (в порядке списка,
    дедуп по корню) — хук обхода канала перебирает их по убыванию приоритета."""
    roots: list[str] = []
    seen: set[str] = set()
    for source in sources:
        root = _youtube_channel_root(str(source.get("url") or ""))
        if root and root not in seen:
            seen.add(root)
            roots.append(root)
    return roots


def _has_direct_topic_video(
    sources: list[dict[str, Any]], question: str
) -> bool:
    """Есть ли среди источников ПРЯМАЯ ссылка на видео YouTube, чей заголовок
    пересекается с словами вопроса? Тогда «залезать» в ленту канала не нужно:
    целевой ролик уже найден поиском."""
    terms = _topic_video_terms(question)
    if not terms:
        return False
    for source in sources:
        url = str(source.get("url") or "")
        host = (urlparse(url).netloc or "").lower()
        if "youtube.com" not in host and "youtu.be" not in host:
            continue
        parsed = urlparse(url)
        haystack = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
        if not _DIRECT_LINK_RE.search(haystack):
            continue
        title_terms = _query_terms(f"{source.get('title') or ''} {haystack}")
        if terms & title_terms:
            return True
    return False


async def _fetch_channel_feed(
    root: str, sources: list[dict[str, Any]], question: str
) -> tuple[list[dict[str, Any]], bool]:
    """Свежие видео/Shorts конкретного YouTube-канала как источники Deep Research.

    Строительный блок хука конца раунда ``channel_feed_hook``: тянет ленту
    ``fetch_youtube_channel_feed`` по корню канала ``root`` и превращает
    элементы в источники вида ``{title, url, domain, snippet, tokens,
    provider}``. Элементы, чей заголовок пересекается с вопросом,
    обогащаются oEmbed (точный title + автор-канал) и идут первыми; остальные
    — компактным списком после них.

    Возвращает ``(feed_sources, exact_hit)``: ``exact_hit`` — среди элементов
    ленты есть ролик/Short с точным совпадением заголовка с ключевыми
    сущностями вопроса, подтверждённым oEmbed: целевой ролик найден, цикл
    раундов Deep Research можно досрочно завершить. При любом сбое —
    ``([], False)`` (лента best-effort, поиск не ломает)."""
    from .services import searxng_crawl

    try:
        items = await asyncio.wait_for(
            searxng_crawl.fetch_youtube_channel_feed(
                root, limit=SEARCH_DEEP_CHANNEL_FEED_LIMIT
            ),
            timeout=SEARCH_DEEP_CHANNEL_FEED_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001 — лента best-effort
        logger.debug("Channel feed %s не удался: %s", root, exc)
        return [], False
    if not items:
        return [], False

    terms = _topic_video_terms(question)
    known_urls = {str(source.get("url") or "") for source in sources}

    def _matches(item: dict[str, Any]) -> int:
        """Число пересечений заголовка элемента с словами вопроса (чем больше,
        тем релевантнее — такие элементы идут наверх и получают oEmbed)."""
        if not terms:
            return 0
        return len(terms & _query_terms(str(item.get("title") or "")))

    # Совпавшие с темой — первыми (по убыванию пересечений), остальные — в
    # исходном порядке ленты (Shorts уже идут первыми из fetch).
    ranked = sorted(items, key=lambda item: -_matches(item))
    matched = [item for item in ranked if _matches(item) > 0][:SEARCH_DEEP_OEMBED_CAP]
    matched_urls = {str(item.get("url") or "") for item in matched}
    rest = [item for item in items if str(item.get("url") or "") not in matched_urls]

    # oEmbed только для совпавших (до 6 параллельно, ~8 с): точный заголовок
    # и имя канала. Остальные элементы идут с заголовком из ленты как есть.
    oembed_results: dict[str, dict[str, str]] = {}
    if matched:
        try:
            metas = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        searxng_crawl.fetch_youtube_video_oembed(str(item.get("url") or ""))
                        for item in matched
                    ),
                    return_exceptions=True,
                ),
                timeout=SEARCH_DEEP_OEMBED_TIMEOUT,
            )
            for item, meta in zip(matched, metas):
                if isinstance(meta, dict) and meta:
                    oembed_results[str(item.get("url") or "")] = meta
        except Exception:  # noqa: BLE001 — oEmbed best-effort
            oembed_results = {}

    exact_hit = False
    feed_sources: list[dict[str, Any]] = []
    for item in matched + rest:
        url = str(item.get("url") or "")
        if not url or url in known_urls:
            continue
        known_urls.add(url)
        meta = oembed_results.get(url, {})
        title = _clean_title(str(meta.get("title") or item.get("title") or ""))
        if not title:
            continue
        # Точное совпадение с вопросом, подтверждённое oEmbed: целевой ролик
        # уже в ленте канала — досрочный выход из цикла раундов Deep Research.
        oembed_title = str(meta.get("title") or "").strip()
        if not exact_hit and oembed_title and _feed_title_matches_question(oembed_title, terms):
            exact_hit = True
        author = str(meta.get("author") or item.get("channel") or "").strip()
        kind = str(item.get("type") or "Video")
        # Компактный сниппет: тип + канал + заголовок — модель видит, что это
        # свежая лента канала, и может сопоставить заголовок с темой вопроса.
        snippet = f"Свежий {kind} канала{f' «{author}»' if author else ''}: {title}"
        snippet = _trim_to_tokens(snippet, min(120, SEARCH_DEEP_SHORT_SNIPPET_TOKENS))
        source: dict[str, Any] = {
            "title": title,
            "url": url,
            "domain": urlparse(url).netloc,
            "snippet": snippet,
            "tokens": count_tokens(snippet),
            "provider": "youtube_channel_feed",
        }
        if author:
            source["author"] = author[:120]
        feed_sources.append(source)
    if feed_sources:
        logger.info(
            "Поиск: лента канала %s дала %d свежих элементов%s",
            root, len(feed_sources),
            " (точное совпадение с вопросом, oEmbed подтвердил)" if exact_hit else "",
        )
    return feed_sources, exact_hit


async def channel_feed_hook(
    sources: list[dict[str, Any]],
    question: str,
    *,
    tried_roots: set[str] | None = None,
    budget_tokens: int = SEARCH_DEEP_BUDGET_TOKENS,
) -> tuple[list[dict[str, Any]], bool]:
    """Хук конца раунда (Follow the Lead): «зайти внутрь» найденного YouTube-канала.

    Вызывается в конце обработки результатов каждого раунда — в Deep Research
    для всех раундов 1–N и в однопроходном режиме Авто/Always. Если среди
    ссылок раунда обнаружена страница канала YouTube (``/@nick``,
    ``/channel/…``), а прямого ролика с ключевыми словами вопроса ещё не
    найдено — тянет свежие видео/Shorts канала через
    ``fetch_youtube_channel_feed`` (каждый канал пробуем один раз за поиск —
    ``tried_roots``) и добавляет элементы ленты в источники в бюджете
    ``budget_tokens``.

    Возвращает ``(sources, exact_hit)``: обновлённый список источников (без
    изменений, если хук не сработал) и ``exact_hit`` — oEmbed подтвердил
    ролик/Short с точным совпадением заголовка с ключевыми сущностями вопроса.
    В Deep Research ``exact_hit`` завершает цикл раундов досрочно: целевой
    ролик уже найден, лишний раунд поисковых запросов не тратим."""
    if _has_direct_topic_video(sources, question):
        return sources, False  # прямой ролик с ключевыми словами уже найден
    tried = tried_roots if tried_roots is not None else set()
    root = next(
        (
            candidate
            for candidate in _youtube_channel_roots(sources)
            if candidate not in tried
        ),
        "",
    )
    if not root:
        return sources, False
    tried.add(root)  # в следующих раундах тот же канал не трогаем повторно
    feed_sources, exact_hit = await _fetch_channel_feed(root, sources, question)
    if not feed_sources:
        return sources, exact_hit
    return fit_sources_to_budget(sources + feed_sources, budget_tokens), exact_hit


async def _video_items_to_sources(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Результаты категории ``videos`` → источники Deep Research того же вида,
    что и ``gather_search_context`` (title/url/domain/snippet/tokens/provider).

    Канал/дата/описание подтягиваются через ``_fetch_media_meta`` (YouTube и
    TikTok отдают их в meta-тегах); позиции ни со сниппетом выдачи, ни с
    описанием пропускаются — как в основном отборе.
    """
    metas = await asyncio.gather(*(_fetch_media_meta(item["url"]) for item in items))
    sources: list[dict[str, Any]] = []
    for item, meta in zip(items, metas):
        url = str(item.get("url") or "")
        snippet = _trim_to_tokens(
            str(item.get("snippet") or meta.get("description") or ""),
            min(250, SEARCH_DEEP_SHORT_SNIPPET_TOKENS),
        )
        if not snippet:
            continue
        source: dict[str, Any] = {
            "title": _clean_title(str(item.get("title") or meta.get("title") or urlparse(url).netloc)),
            "url": url,
            "domain": urlparse(url).netloc,
            "snippet": snippet,
            "tokens": count_tokens(snippet),
            "provider": str(item.get("provider") or "searxng_crawl"),
        }
        author = str(item.get("author") or meta.get("author") or "").strip()
        if author:
            source["author"] = author[:120]
        published = str(item.get("publishedDate") or meta.get("publishedDate") or "").strip()
        if published:
            source["publishedDate"] = published[:40]
        sources.append(source)
    return sources


async def deep_research_events(
    question: str,
    *,
    base_url: str,
    api_key: str,
    model: str,
    settings: dict[str, Any] | None = None,
):
    """Async-генератор Deep Research: ``round`` на раунд, ``decision`` после раунда
    (решение + мысли модели) и финальное ``done``.

    Раунд 1 — 2–3 широких запроса (выдержки ~500 токенов на источник).
    Раунд 2 — всегда: модель анализирует выдачу (лёгкое мышление) и формулирует
    уточнения; её ``reason`` и ``thought`` уходят в событие этого раунда.
    Раунды 2–3 берут до ``SEARCH_DEEP_FOLLOWUP_SOURCES`` (4–5) лучших URL: при
    отборе прямые ссылки на видео/посты (``/watch?v=``, ``/shorts/``,
    ``/video/``, ``/status/``, ``/posts/``) ставятся выше главных страниц
    каналов/профилей; для видео-тем параллельно с обычным поиском опрашивается
    SearXNG в категории ``videos`` (прямые ссылки на ролики TikTok / YouTube
    Shorts). В конце обработки результатов каждого раунда, если среди источников
    есть страница YouTube-канала (``/@nick``, ``/channel/…``), но нет прямого
    тематического видео, свежая лента канала (последние видео/Shorts)
    подтягивается и становится источниками следующего раунда (совпавшие по
    теме — с oEmbed-заголовками). Если oEmbed подтвердил точное совпадение
    заголовка ленты с вопросом — цикл раундов завершается досрочно (early
    exit) и переходим сразу к генерации ответа. После Раунда 2 —
    обязательный ``decision``-шаг: текст решения
    («перехожу к ответу» / «запускаю Раунд 3») и мысли модели после прочтения
    страниц. Раунд 3 — только если модель сообщила о прямых противоречиях или
    отсутствии ключевых фактов. Суммарный бюджет выдержек —
    SEARCH_DEEP_BUDGET_TOKENS. Если Раунд 1 не дал ни одного источника,
    дальнейшие раунды не запускаются.
    """
    settings = settings or load_settings()
    round1 = await plan_web_search(
        question, mode="always", base_url=base_url, api_key=api_key, model=model
    )
    round1 = (round1 or [])[:SEARCH_DEEP_ROUND1_QUERIES] or [question[:200]]
    queries = list(round1)
    diagnostics = _new_diagnostics()
    sources = await gather_search_context(
        question, round1, settings=settings, max_sources=MAX_SOURCES + 1, diagnostics=diagnostics
    )
    # Конец обработки результатов Раунда 1 (Follow the Lead): если среди ссылок
    # есть страница канала (/ @nick, /channel/…), но прямого тематического
    # видео ещё нет — заходим «внутрь» канала и тянем его свежие видео/Shorts.
    # Точное совпадение, подтверждённое oEmbed, сразу пропустит цикл раундов
    # (early exit). Своего события не эмиттим: новые источники видны в counts
    # события раунда и в финальном done (фронт не меняется).
    channel_roots_tried: set[str] = set()
    sources, exact_hit = await channel_feed_hook(
        sources, question, tried_roots=channel_roots_tried
    )
    yield {
        "type": "round",
        "round": 1,
        "queries": round1,
        "found": len(sources),
        "totalSources": len(sources),
        "diagnostics": diagnostics,
    }
    if not sources:
        # Раунд 1 пуст (поисковик заблокирован даже с резервными источниками) —
        # раунды 2–3 ничего не найдут, сразу отдаём управление модели.
        diagnostics["error"] = diagnostics.get("error") or (
            "Раунд 1 не нашёл источников: дальнейшие раунды Deep Research пропущены"
        )
        yield {
            "type": "done",
            "queries": queries,
            "sources": [],
            "stoppedAfterRound1": True,
            "media": {},
            "products": [],
            "captcha_required": False,
            "diagnostics": diagnostics,
        }
        return

    need_more = True  # раунд 2 выполняется всегда
    contradictions = False
    reason = ""
    thought = ""
    # Уточнения, полученные анализом после предыдущего раунда:
    # (запросы, reason, thought) — не зовём модель дважды на один и тот же анализ.
    pending: tuple[list[str], str, str] | None = None
    for round_no in range(2, SEARCH_DEEP_ROUNDS + 1):
        if exact_hit:
            # Лента канала уже дала целевой ролик (oEmbed подтвердил точное
            # совпадение заголовка) — лишний раунд поисковых запросов не тратим.
            break
        if round_no > 2 and not (need_more or contradictions):
            break
        if pending is not None:
            followups, reason, thought = pending
            pending = None
        else:
            followups, need_more, contradictions, reason, thought = await plan_followup_queries(
                question, sources, queries, base_url=base_url, api_key=api_key, model=model
            )
        if not followups and round_no == 2:
            followups = _dedupe_fresh(_fallback_queries(question), queries)
        if not followups:
            break
        round_diagnostics = _new_diagnostics()
        exclude_urls = {source["url"] for source in sources}
        # Видео-тема: параллельно с обычным поиском опрашиваем SearXNG в
        # категории videos — прямые ссылки на ролики TikTok и YouTube Shorts.
        video_topic = wants_media(question) or any(wants_media(q) for q in followups)

        async def _round_videos() -> list[dict[str, Any]]:
            if not video_topic:
                return []
            return await _deep_videos_category_results(followups, settings, exclude_urls)

        new_sources, video_items = await asyncio.gather(
            gather_search_context(
                question,
                followups,
                settings=settings,
                max_sources=SEARCH_DEEP_FOLLOWUP_SOURCES,
                snippet_tokens=SEARCH_DEEP_SHORT_SNIPPET_TOKENS,
                exclude_urls=exclude_urls,
                diagnostics=round_diagnostics,
            ),
            _round_videos(),
        )
        if video_items:
            known_urls = {item["url"] for item in new_sources}
            video_extra = [
                source
                for source in await _video_items_to_sources(video_items)
                if source["url"] not in known_urls
            ]
            if video_extra:
                # Устойчивая сортировка по приоритету: прямые ссылки на видео
                # поднимаются в начало раунда и не режутся бюджетом контекста.
                new_sources = new_sources + video_extra
                new_sources.sort(key=lambda source: _link_priority(source["url"]), reverse=True)
        queries += followups
        sources = fit_sources_to_budget(
            sources + new_sources, SEARCH_DEEP_BUDGET_TOKENS
        )
        # Конец обработки результатов раунда: тот же хук канала (Follow the
        # Lead). Точное совпадение из ленты (oEmbed подтвердил) прерывает цикл
        # раундов досрочно — без post-раундового анализа и лишних запросов.
        sources, exact_hit = await channel_feed_hook(
            sources, question, tried_roots=channel_roots_tried
        )
        # reason/thought — мысли модели МЕЖДУ раундами (планирование этого раунда).
        yield {
            "type": "round",
            "round": round_no,
            "queries": followups,
            "reason": reason,
            "thought": thought,
            "found": len(new_sources),
            "totalSources": len(sources),
            "diagnostics": round_diagnostics,
        }
        if exact_hit:
            break  # целевой ролик уже найден в ленте канала — раунды не нужны
        if round_no < SEARCH_DEEP_ROUNDS:
            # Анализ ПОСЛЕ раунда (модель уже прочитала страницы нового раунда):
            # обязательный отдельный шаг с решением — нужен ли следующий раунд.
            next_followups, need_more, contradictions, reason, thought = (
                await plan_followup_queries(
                    question, sources, queries, base_url=base_url, api_key=api_key, model=model
                )
            )
            if need_more or contradictions:
                verdict = reason or "источники расходятся в ключевых фактах"
                decision_text = f"Запускаю Раунд {round_no + 1} для проверки: {verdict}"
            else:
                verdict = reason or "противоречий нет, фактов достаточно"
                decision_text = f"Анализ после Раунда {round_no}: {verdict}, перехожу к ответу"
            yield _decision_event(
                round_no, decision_text, reason, thought, need_more, contradictions
            )
            if not (need_more or contradictions):
                break
            if not next_followups:
                break
            pending = (next_followups, reason, thought)
    # Медиа-карточки (videos / images) для запросов про видео, стримы, обзоры,
    # музыку и картинки — в метаданные финального события для фронтенда.
    media = await collect_media_cards(question, queries, settings=settings)
    # Вайб-шопинг (Этап 2), Вектор В: независимые обзоры/замеры товара —
    # дополнительные источники для ответа модели (батарея, охлаждение, TGP…).
    sources = await extend_sources_with_reviews(sources, question, settings=settings)
    # Витрина товаров («Вайб-шопинг»): карточки продуктов + флаг капчи. Deep
    # Research — всегда с План Б (соседние конфигурации + аналоги).
    shopping = await collect_product_cards(
        question, queries, settings=settings, deep=True
    )
    yield {
        "type": "done",
        "queries": queries,
        "sources": sources,
        "media": media,
        "products": shopping.get("products") or [],
        "captcha_required": bool(shopping.get("captcha_required")),
        "diagnostics": diagnostics,
    }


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
{{"search": true или false, "queries": ["..."]}}
Если search=false, queries может быть пустым. Если search=true — queries должен содержать
РОВНО 3 сухих запроса СТРОГО по 3–4 ключевых слова-существительных (телеграфный
стиль: без предложений, без глаголов-команд «найди/поищи/подбери/покажи», без пустых
оценочных слов «лучший/оптимальный/хороший/недавний», без общих хвостов
«игры/стрим/речи/характеристики/отзывы», без скобок и слэшей; операторы site:/filetype:
и точные фразы в кавычках "..." — где уместно):
запрос 1 — на языке пользователя (Hypothesis-Driven: твои знания о точных датах,
разработчиках, версиях + операторы site:/filetype: где уместно); запрос 2 — та же тема на
английском/латинице (ники и названия моделей транслитерируй: Кимлидер → Kimi K2);
запрос 3 — боковой (Lateral Look: смежные версии, площадки, альтернативные названия,
новинки линейки). Если запрос касается старых событий (1980–2015 гг.), прошлых
конференций, удалённых сайтов или ретро-документов — включи в один из запросов
site:web.archive.org или archive.org в связке с точным годом и ключевыми словами.
КАТЕГОРИЧЕСКИ запрещено выдумывать прямые URL из памяти — только текст поискового запроса."""

_PLANNER_PROMPT = """Веб-поиск будет выполнен ПЕРЕД ответом на этот запрос.

Составь ПОИСКОВЫЕ ЗАПРОСЫ — это не предложения человеку, а сухие наборы
КЛЮЧЕВЫХ СУЩНОСТЕЙ (телеграфный стиль) через пробел. В каждом запросе СТРОГО 3–4 ключевых
слова и ничего лишнего:
— НЕ пиши глаголы-команды обращённые к ассистенту: найди, поищи, подбери, покажи,
  найди в интернете, find, search, show;
— НЕ пиши пустые оценочные слова: лучший, оптимальный, хороший, недавний,
  подходящий, best, good, optimal, recent;
— НЕ пиши общие хвосты, не сужающие поиск: игры, стрим, речи, характеристики,
  отзывы, games, stream, review, comments;
— НЕ пиши целыми предложениями, вопросами, без скобок и слэшей.

Что ДОЛЖНО быть в запросе: имена собственные, названия продуктов/моделей, ники,
термины, а также — где уместно — операторы и точные фразы в кавычках:
site:huggingface.co, site:github.com, site:ixbt.com, site:4pda.to,
site:reddit.com, site:web.archive.org, filetype:pdf.
Фразу, которая должна совпасть дословно, заключай в двойные кавычки: "динамический микрофон".
Для видео/стримов/блогерских запросов НЕ привязывай жёстко к site:youtube.com /
site:tiktok.com — площадку отберёт поисковик, а жёсткий site: только сузит выдачу.

Архивный поиск (Wayback Machine): если запрос касается старых событий (1980–2015 гг.),
прошлых конференций, удалённых или сильно изменённых сайтов, ретро-железа/ПО или
архивных документов — ОДИН из трёх запросов ОБЯЗАНО содержать site:web.archive.org
или archive.org в связке с ТОЧНЫМ годом события и ключевыми словами (например:
«site:web.archive.org Comdex 1997», «archive.org Windows XP запуск 2001»). Год не
теряй — он якорь архивного поиска; для такого запроса допустимо до 5 слов
(оператор + год + ключевые слова), остальное — по правилам телеграфного стиля.

Формат — РОВНО ТРИ запроса:
1. Прямой запрос №1 (Hypothesis-Driven): НА ЯЗЫКЕ ПОЛЬЗОВАТЕЛЯ. Опирайся на СВОИ
   ЗНАНИЯ о теме — точные даты, разработчиков, версии, официальные названия,
   вероятные продукты — и составь прицельный набор сущностей.
2. Прямой запрос №2: та же тема с другого угла (анонс, утечка, сравнение,
   документация, обсуждение) — на английском/латинице; ники, имена и названия
   моделей транслитерируй (Кимлидер → Kimi K2, Чопокомпик → chopocompik).
3. Боковой запрос (Lateral Look — «смотреть по сторонам»): смежные версии,
   площадки, альтернативные названия, новинки линейки, вариации продукта или
   частые путаницы по теме.

Примеры («Хорошо» / «Плохо»):
Запрос: «Найди недавний ролик Чопокомпика про вайбкодинг игры на стриме у xQc»
  Хорошо: "Чопокомпик xQc вайбкодинг" · "chopocompik xQc"
  Плохо: "найди недавний ролик Чопокомпика игры на стриме" — команды и общие
         хвосты (игры, стрим), сущности потеряны.
Запрос: «Подбери оптимальный бюджетный USB-микрофон для речи чтобы не ловил шум колонок»
  Хорошо: "Fifine K688 Samson Q2U" · "динамический USB микрофон кардиоидный" ·
          "dynamic USB microphone noise rejection"
  Плохо: "подбери оптимальный микрофон для речи" — команда вместо сущностей.

КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО выдумывать прямые URL из памяти — передавай только текст
поискового запроса (операторы site:... / filetype:... внутри запроса разрешены,
ссылок вида http:// — нет). URL-адреса найдёт сам поисковик.
Не задавай вопросов — только готовые запросы.

Запрос:
\"\"\"{question}\"\"\"

Ответь СТРОГО одним JSON-объектом без пояснений и без markdown:
{{"search": true, "queries": ["прямой запрос 1", "прямой запрос 2", "боковой запрос 3"]}}"""

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
# Блоки размышлений reasoning-моделей внутри content (Gemma/DeepSeek-R1 style).
_THINK_RE = re.compile(r"<(think|thinking|reasoning)>(.*?)</\1>", re.IGNORECASE | re.DOTALL)


def _extract_thought(message: dict[str, Any], content: str) -> tuple[str, str]:
    """Мысли модели: ``reasoning_content`` сервера и/или блоки ``<think>…</think>``.

    Возвращает ``(thought, content_без_блоков_мыслей)`` — JSON парсится уже по чистому
    content, а thought уходит в трассировку UI (шаги между раундами Deep Research).
    """
    thought = str(message.get("reasoning_content") or message.get("reasoning") or "").strip()
    blocks = [m.group(2).strip() for m in _THINK_RE.finditer(content) if m.group(2).strip()]
    if blocks:
        thought = "\n\n".join(([thought] if thought else []) + blocks).strip()
    clean = _THINK_RE.sub("", content).strip() if blocks else content
    return thought, clean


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


async def _ask_llm_for_json_and_thought(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    *,
    reasoning_effort: str | None = None,
    max_tokens: int = 800,
) -> tuple[dict[str, Any] | None, str]:
    """Один не-стриминговый вызов локальной модели, ожидающий JSON.

    С ``reasoning_effort`` (например ``"low"``) модель лёгким мышлением обдумывает
    задачу; её размышления (``reasoning_content`` или ``<think>…</think>``)
    возвращаются отдельно в ``thought`` — интерфейс показывает их в шагах
    Deep Research между раундами и после них. Если сервер не принимает
    ``reasoning_effort`` (4xx), запрос повторяется без него.
    """
    base = _normalize_api_base(base_url)
    if not base or not model:
        return None, ""
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(timeout=CLASSIFY_TIMEOUT) as client:
            response = await client.post(f"{base}/chat/completions", json=payload, headers=headers)
            if response.status_code >= 400 and reasoning_effort:
                payload.pop("reasoning_effort", None)
                response = await client.post(f"{base}/chat/completions", json=payload, headers=headers)
            if response.status_code >= 400:
                return None, ""
            data = response.json()
        choice = (data.get("choices") or [{}])[0] if isinstance(data, dict) else {}
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):  # мультимодальный формат some servers
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        content = str(content or "")
        thought, clean = _extract_thought(message, content)
        match = _JSON_RE.search(clean) or _JSON_RE.search(content)
        if not match:
            return None, thought
        try:
            parsed = json.loads(match.group(0))
        except ValueError:
            return None, thought
        return (parsed if isinstance(parsed, dict) else None), thought
    except Exception as exc:
        logger.debug("Поиск: LLM-классификатор недоступен: %s", exc)
        return None, ""


async def _ask_llm_for_json(
    base_url: str, api_key: str, model: str, prompt: str
) -> dict[str, Any] | None:
    """Один дешёвый не-стриминговый вызов локальной модели, ожидающий JSON."""
    parsed, _ = await _ask_llm_for_json_and_thought(base_url, api_key, model, prompt)
    return parsed


# Скобки/слэши в коротком запросе — шум: поисковик путается в них чаще, чем в
# ключевых словах. Двойные кавычки "..." НЕ шум — это точная фраза, её сохраняем.
_QUERY_JUNK_RE = re.compile(r"[()\[\]/\\|'`«»]+")

# «Человеческий» шум в запросах: глаголы-команды обращённые к ассистенту и пустые
# оценочные слова. Выкидываются поштучно в _compact_query; legit-слова поиска
# (топ, бюджетный, дешёвый, поиск) при этом НЕ фильтруются.
_QUERY_CMD_RE = re.compile(
    r"^(?:най\w+|поищ\w+|ищи|ищет|подбер\w+|выбер\w+|выбр(?:ать|аться|ись|и|у)|покаж\w+|посмотр\w+|"
    r"глянь|гляну\w+|выведи|find\w*|search\w*|seek\w*|look\w*|show\w*|"
    r"pick\w*|choos\w*|select\w*|fetch\w*|get)\b",
    re.IGNORECASE,
)
_QUERY_EVAL_RE = re.compile(
    r"^(?:лучш\w*|оптимальн\w*|хорош\w*|недавн\w*|подходящ\w*|нужн\w*|удобн\w*|"
    r"отличн\w*|крут\w*|топов\w*|best|better|good|great|nice|optimal\w*|"
    r"recent\w*|latest\w*|perfect\w*)\b",
    re.IGNORECASE,
)


# Общие хвосты запросов: существительные, не сужающие поиск («... вайбкодинг игры
# на стриме» → «игры»/«стриме» только шумят), плюс вопросительные слова.
# Выкидываются в _compact_query. Формы перечислены явно: «игровой», «стример»,
# «стриминг» — сужающие сущности, это НЕ хвосты, их не трогаем.
_QUERY_FILLER_RE = re.compile(
    r"^(?:игр(?:у|е|ой|ах|ы|а)?\b|"
    r"стрим(?:а|е|у|ом|ы|ов)?\b|"
    r"реч(?:ь|и|ью|ей)\b|"
    r"характеристик\w*|отзыв\w*|"
    r"как(?:ой|ая|ое|ие|их|им)?\b|что\w*|почему|зачем|где|когда|куда|"
    r"games?\b|streams?\b|reviews?\b|comments?\b|specs?|"
    r"how|what|why|where|when|which|who)\b",
    re.IGNORECASE,
)

# Висячие служебные слова в ХВОСТЕ: после выкинутого шума или обрезки хвоста
# («вайбкодинг игры на стриме» → «вайбкодинг на») отклеиваются с конца.
_QUERY_DANGLING_RE = re.compile(
    r"^(?:и|а|но|или|на|в|во|с|со|по|за|из|от|до|для|о|об|про|у|к|без|"
    r"and|or|with|for|about|the|a|an|to|of|in|on|at|by|from)\b",
    re.IGNORECASE,
)

# Жёсткая привязка площадки/типа файла: для медиа-запросов выкидывается.
_QUERY_SITE_RE = re.compile(r"^(?:site|filetype):", re.IGNORECASE)


def _compact_query(text: str) -> str:
    """Короткий точный поисковый запрос (СТРОГО 3–4 ключевых слова).

    Заменяет скобки/слэши на пробелы (кавычки "..." точной фразы сохраняются),
    выкидывает одиночные пунктуационные токены и схлопывает пробелы. Дополнительно
    поштучно выбрасывает «человеческий» шум: глаголы-команды (найди/поищи/подбери/
    покажи/find/show), пустые оценочные слова (лучший/оптимальный/хороший/недавний/
    best) и общие хвосты (игры/стрим/речи/характеристики/отзывы). Хвост обрезается
    до 4 слов — длинные запросы размывают выдачу; висячие служебные слова («... на»,
    «... для») отклеиваются с конца. Для медиа-запросов (видео/стрим/обзор)
    снимается жёсткая привязка site:/filetype: — площадку отберёт поисковик.
    Архивный запрос (archive.org / Wayback Machine) может тянуть на 5 слов:
    оператор site:web.archive.org + точный год + ключевые слова — иначе год
    отрезается последним и архивный поиск теряет якорь.
    """
    text = _QUERY_JUNK_RE.sub(" ", str(text or ""))
    words: list[str] = []
    for word in text.split():
        if not re.search(r"[\w@:.]", word):
            continue
        # Слово с кавычкой — точная фраза: фильтры её не трогают.
        if '"' not in word and (
            _QUERY_CMD_RE.match(word)
            or _QUERY_EVAL_RE.match(word)
            or _QUERY_FILLER_RE.match(word)
        ):
            continue
        words.append(word)
    # Медиа-запрос: жёсткий site:/filetype: только сужает выдачу — категории
    # videos/images SearXNG и сам поисковик отберут площадку.
    if wants_media(" ".join(words)):
        words = [w for w in words if not _QUERY_SITE_RE.match(w)]
    # Висячие служебные слова в хвосте после выкинутого шума.
    while words and _QUERY_DANGLING_RE.match(words[-1]):
        words.pop()
    # Строгий лимит: 3–4 ключевых слова; архивный запрос (archive.org) — до 5,
    # чтобы точный год не отрезался хвостом.
    limit = 5 if "archive.org" in " ".join(words).lower() else 4
    return " ".join(words[:limit])


def _clean_queries(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    queries: list[str] = []
    for item in raw:
        # Кавычки с краёв НЕ снимаем: точная фраза «"..."» важна для поисковика.
        text = re.sub(r"^[\s\-–—»'`]+|[\s'`,;]+$", "", str(item or "")).strip()
        text = _compact_query(text)
        if text and text.lower() not in {q.lower() for q in queries}:
            queries.append(text[:200])
    return queries[:MAX_SEARCH_QUERIES]


def _fallback_queries(question: str) -> list[str]:
    """Аварийные запросы без LLM: начало вопроса после фильтра шума (не более
    4 ключевых слов) + год."""
    short = _compact_query(" ".join(str(question or "").split()[:8]))
    queries = [short]
    year = time.strftime("%Y")
    if short and year not in short:
        queries.append(f"{short} {year}")
    return [q for q in queries if q][:MAX_SEARCH_QUERIES]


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
