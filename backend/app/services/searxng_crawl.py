"""Локальный стек веб-поиска LAS: SearXNG + Crawl4AI (Docker).

Стек описан в ``docker-compose.yml`` в корне проекта:

* ``las-searxng``   — метасearch-движок (JSON API: GET ``/search?format=json``);
* ``las-crawl4ai``  — headless-браузер (Playwright/Chromium): POST ``/crawl``,
  с 0.9.x сервер secure-by-default — запросы авторизуются заголовком
  ``Authorization: Bearer <CRAWL4AI_API_TOKEN>`` (значение по умолчанию
  дублируется в docker-compose.yml), ``GET /health`` — без авторизации.

Профиль браузера Crawl4AI (cookies / local storage) смонтирован в
``./crawl4ai_profile`` и передаётся через ``BrowserConfig.user_data_dir`` —
сессии между запросами и перезапусками контейнера переживают.

Если контейнеры не подняты, ``ensure_search_stack()`` один раз за процесс
пытается выполнить ``docker compose up -d`` в корне проекта и ждёт готовности
(образ crawl4ai крупный — первый pull может занять минуты; поиск при этом
не блокируется надолго: вызывающая сторона ограничивает бюджет таймаутом).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import time
from typing import Any
from urllib.parse import urljoin

import httpx

from ..config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# ─── Адреса и токен (совпадают с docker-compose.yml) ────────────────────────
SEARXNG_URL = os.getenv("LAS_SEARXNG_URL", "http://127.0.0.1:8888").rstrip("/")
CRAWL4AI_URL = os.getenv("LAS_CRAWL4AI_URL", "http://127.0.0.1:11235").rstrip("/")
CRAWL4AI_API_TOKEN = os.getenv("CRAWL4AI_API_TOKEN", "las-crawl4ai-local")
# Профиль Chromium внутри контейнера las-crawl4ai (том ./crawl4ai_profile).
CRAWL4AI_PROFILE_DIR = "/root/.crawl4ai_profile"

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Зонды готовности: короткие таймауты (стек либо отвечает мгновенно, либо не поднят).
_PROBE_TIMEOUT = httpx.Timeout(4.0, connect=2.0)
# Запросы к API: поиск — до 10 с, обход страницы — до 60 с (ренеринг тяжёлый).
_SEARXNG_TIMEOUT = httpx.Timeout(10.0, connect=4.0)
_CRAWL_TIMEOUT = httpx.Timeout(60.0, connect=5.0)

# Кэш здоровья стека (mono-time, searxng_ok, crawl4ai_ok): повторные опросы
# в пределах TTL не выполняем, чтобы поиск не тратил бюджет на зонды.
_HEALTH_TTL_SECONDS = 15.0
_health_cache: tuple[float, bool, bool] | None = None
# ``docker compose up -d`` Attempts выполняем максимум один раз за процесс.
_compose_up_started = False

# Признаки капчи / антибота в выдаче страницы (lowercase-подстроки).
_ANTI_BOT_MARKERS = (
    "captcha",
    "are you a robot",
    "are you robot",
    "unusual traffic",
    "checking your browser",
    "just a moment",
    "cf-chl",
    "cf_chl",
    "challenge-platform",
    "perimeterx",
    "datadome",
    "bot detection",
    "verify you are human",
    "pardon our interruption",
)


class SearchStackError(RuntimeError):
    """Ошибка локального стека SearXNG/Crawl4AI с понятным сообщением."""


# ---------------------------------------------------------------------------
# Готовность стека и автозапуск (docker compose up -d)
# ---------------------------------------------------------------------------


async def _probe_searxng(client: httpx.AsyncClient) -> bool:
    """Жив ли SearXNG: любой HTTP-ответ на /search считается признаком жизни
    (403 без формата json тоже значит «сервер работает»)."""
    try:
        response = await client.get(f"{SEARXNG_URL}/search", params={"q": "ping"})
        return True
    except httpx.HTTPError:
        return False


async def _probe_crawl4ai(client: httpx.AsyncClient) -> bool:
    """Жив ли Crawl4AI: GET /health не требует авторизации."""
    try:
        response = await client.get(f"{CRAWL4AI_URL}/health")
        return response.status_code < 500
    except httpx.HTTPError:
        return False


def _compose_up() -> bool:
    """``docker compose up -d`` в корне проекта (без окна консоли).
    True — команда завершилась с кодом 0. Ошибок не бросает."""
    try:
        result = subprocess.run(
            ["docker", "compose", "up", "-d"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            logger.warning(
                "docker compose up -d завершился с кодом %d: %s",
                result.returncode,
                (result.stderr or result.stdout or "").strip()[:400],
            )
            return False
        return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Не удалось выполнить docker compose up -d: %s", exc)
        return False


async def _probe_stack() -> tuple[bool, bool]:
    """Одновременные зонды обоих сервисов."""
    async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT) as client:
        searxng_ok, crawl4ai_ok = await asyncio.gather(
            _probe_searxng(client), _probe_crawl4ai(client)
        )
    return searxng_ok, crawl4ai_ok


async def ensure_search_stack(
    wait_ready_seconds: float = 90.0,
) -> dict[str, Any]:
    """Гарантирует, что локальный стек поиска поднят, и возвращает состояние.

    Порядок: (1) быстрый зонд обоих сервисов (кэш 15 с); (2) если хоть один
    недоступен — ``docker compose up -d`` (один раз за процесс) и опрос
    готовности до ``wait_ready_seconds``. Возвращает
    ``{"searxng": bool, "crawl4ai": bool, "started": bool}``."""
    global _health_cache, _compose_up_started

    now = time.monotonic()
    if _health_cache is not None and now - _health_cache[0] < _HEALTH_TTL_SECONDS:
        _, searxng_ok, crawl4ai_ok = _health_cache
        if searxng_ok and crawl4ai_ok:
            return {"searxng": True, "crawl4ai": True, "started": False}

    searxng_ok, crawl4ai_ok = await _probe_stack()
    started = False
    if not (searxng_ok and crawl4ai_ok) and not _compose_up_started:
        _compose_up_started = True
        started = await asyncio.to_thread(_compose_up)
        if started:
            deadline = time.monotonic() + wait_ready_seconds
            while time.monotonic() < deadline:
                await asyncio.sleep(3.0)
                searxng_ok, crawl4ai_ok = await _probe_stack()
                if searxng_ok and crawl4ai_ok:
                    break

    _health_cache = (time.monotonic(), searxng_ok, crawl4ai_ok)
    return {"searxng": searxng_ok, "crawl4ai": crawl4ai_ok, "started": started}


# ---------------------------------------------------------------------------
# SearXNG: JSON API поиска
# ---------------------------------------------------------------------------


def _normalize_searxng_results(payload: Any, limit: int) -> list[dict[str, Any]]:
    """Сырой JSON SearXNG → список ``{title, url, snippet}``."""
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise SearchStackError("В ответе SearXNG нет поля results")
    items: list[dict[str, Any]] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "").strip()
        if not url:
            continue
        items.append(
            {
                "title": str(entry.get("title") or "").strip(),
                "url": url,
                "snippet": str(entry.get("content") or entry.get("snippet") or "").strip(),
            }
        )
        if len(items) >= limit:
            break
    return items


async def searxng_search(
    query: str, categories: str = "general", limit: int = 8
) -> list[dict[str, Any]]:
    """Поиск через локальный SearXNG (GET /search, format=json).

    Возвращает список ``{title, url, snippet}`` (не более ``limit``).
    Бросает ``SearchStackError`` с понятным сообщением при недоступности или
    некорректном ответе."""
    query = str(query or "").strip()
    if not query:
        raise SearchStackError("Пустой поисковый запрос")
    params = {"q": query, "format": "json", "categories": categories or "general"}
    try:
        async with httpx.AsyncClient(timeout=_SEARXNG_TIMEOUT) as client:
            response = await client.get(f"{SEARXNG_URL}/search", params=params)
    except httpx.HTTPError as exc:
        raise SearchStackError(
            f"SearXNG ({SEARXNG_URL}) недоступен: {exc.__class__.__name__}. "
            "Проверьте: docker compose up -d"
        ) from exc
    if response.status_code == 403:
        raise SearchStackError(
            "SearXNG отклонил JSON-запрос (403): в searxng/settings.yml должен "
            "быть включён формат json (search.formats: [html, json])"
        )
    if response.status_code >= 400:
        raise SearchStackError(f"SearXNG вернул HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise SearchStackError(
            f"SearXNG ({SEARXNG_URL}) вернул не JSON — проверьте settings.yml"
        ) from exc
    return _normalize_searxng_results(payload, max(1, int(limit)))


# ---------------------------------------------------------------------------
# Crawl4AI: обход страницы с сохранением cookies + фоллбэк httpx+BeautifulSoup
# ---------------------------------------------------------------------------


def _looks_like_antibot(text: str) -> bool:
    lowered = (text or "")[:20000].lower()
    return any(marker in lowered for marker in _ANTI_BOT_MARKERS)


def _extract_markdown(item: dict[str, Any]) -> str:
    """markdown из результата /crawl: строка либо объект
    {raw_markdown, generated_markdown} — приоритет у сгенерированного."""
    markdown = item.get("markdown")
    if isinstance(markdown, dict):
        return str(
            markdown.get("generated_markdown") or markdown.get("raw_markdown") or ""
        )
    return str(markdown or "")


def _extract_images(item: dict[str, Any]) -> list[str]:
    """Список src изображений страницы (media.images результата /crawl)."""
    media = item.get("media")
    images = media.get("images") if isinstance(media, dict) else None
    if not isinstance(images, list):
        return []
    srcs: list[str] = []
    for image in images:
        src = str((image or {}).get("src") or "").strip() if isinstance(image, dict) else ""
        if src:
            srcs.append(src)
    return srcs


def _crawl_payload(url: str) -> dict[str, Any]:
    """Тело POST /crawl: обёртка {"type": ClassName, "params": {...}} обязательна
    для не-примитивных полей (browser_config / crawler_config)."""
    return {
        "urls": [url],
        "browser_config": {
            "type": "BrowserConfig",
            "params": {
                "user_agent": BROWSER_USER_AGENT,
                # Постоянный профиль Chromium: cookies переживают запросы
                # (том ./crawl4ai_profile → /root/.crawl4ai_profile).
                "user_data_dir": CRAWL4AI_PROFILE_DIR,
                "headless": True,
            },
        },
        "crawler_config": {
            "type": "CrawlerRunConfig",
            "params": {
                "page_timeout": 45000,
                "wait_until": "domcontentloaded",
                "magic": True,
                "cache_mode": "bypass",
            },
        },
    }


async def _fallback_fetch(url: str) -> dict[str, Any]:
    """Резервный обход без браузера: httpx + BeautifulSoup (чистый текст
    и абсолютные src картинок). Вызывается, когда Crawl4AI ещё не прогрет
    или выдал капчу/антибот."""
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru,en-US;q=0.8,en;q=0.6",
    }
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(20.0, connect=6.0),
        follow_redirects=True,
        headers=headers,
    ) as client:
        response = await client.get(url)
    html = response.text or ""
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:  # pragma: no cover
        raise SearchStackError(
            "BeautifulSoup4 не установлена: "
            "backend\\.venv\\Scripts\\python.exe -m pip install beautifulsoup4 lxml"
        ) from exc
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    title_tag = soup.find("title")
    title = title_tag.get_text(" ", strip=True) if title_tag else ""
    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()
    images: list[str] = []
    base = str(response.url)
    for img in soup.find_all("img"):
        src = str(img.get("src") or "").strip()
        if src:
            images.append(urljoin(base, src))
    text = re.sub(r"\n{3,}", "\n\n", soup.get_text("\n", strip=True))
    return {
        "url": url,
        "final_url": base,
        "title": title,
        "markdown": text,
        "images": images,
        "source": "fallback",
        "captcha": _looks_like_antibot(html),
        "status_code": response.status_code,
        "error": "",
    }


async def crawl4ai_fetch(url: str) -> dict[str, Any]:
    """Открывает страницу через локальный Crawl4AI (постоянный профиль браузера)
    и возвращает чистый Markdown со списком изображений.

    Возвращает словарь::

        {
          "url": исходный URL,
          "final_url": итоговый URL (после редиректов),
          "title": заголовок страницы,
          "markdown": чистый Markdown (или текст в режиме фоллбэка),
          "images": [src, ...],       # media.images результата /crawl
          "source": "crawl4ai" | "fallback",
          "captcha": bool,            # антибот/капча обнаружена
          "status_code": int | None,
          "error": str,               # "" — если всё успешно
        }

    Если Crawl4AI недоступен (контейнер ещё докачивается / не поднят) или
    выдал капчу — безопасный фоллбэк на httpx + BeautifulSoup. Ошибок не
    бросает: сбой зафиксирован в ``error``."""
    url = str(url or "").strip()
    if not url:
        raise SearchStackError("Пустой URL")

    headers = {
        "Authorization": f"Bearer {CRAWL4AI_API_TOKEN}",
        "Content-Type": "application/json",
    }
    crawl_error = ""
    try:
        async with httpx.AsyncClient(timeout=_CRAWL_TIMEOUT) as client:
            response = await client.post(f"{CRAWL4AI_URL}/crawl", json=_crawl_payload(url), headers=headers)
        if response.status_code >= 400:
            crawl_error = f"Crawl4AI вернул HTTP {response.status_code}"
        else:
            data = response.json()
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list) or not results:
                # Одиночный /crawl может вернуть объект результата без обёртки.
                results = [data] if isinstance(data, dict) and data.get("markdown") else []
            if not results or not isinstance(results[0], dict):
                crawl_error = "В ответе Crawl4AI нет результата"
            else:
                item = results[0]
                markdown = _extract_markdown(item)
                captcha = _looks_like_antibot(markdown + " " + str(item.get("html") or ""))
                if item.get("success") is False and not markdown:
                    crawl_error = str(item.get("error_message") or "страница не открылась")
                elif captcha:
                    crawl_error = "страница защищена капчей/антиботом"
                else:
                    return {
                        "url": url,
                        "final_url": str(item.get("url") or url),
                        "title": str((item.get("metadata") or {}).get("title") or "")
                        if isinstance(item.get("metadata"), dict)
                        else "",
                        "markdown": markdown,
                        "images": _extract_images(item),
                        "source": "crawl4ai",
                        "captcha": False,
                        "status_code": item.get("status_code"),
                        "error": "",
                    }
    except (httpx.HTTPError, ValueError) as exc:
        crawl_error = f"Crawl4AI недоступен: {exc.__class__.__name__}"

    logger.info("Crawl4AI-обход %s не сработал (%s) — фоллбэк httpx+bs4", url, crawl_error)
    try:
        result = await _fallback_fetch(url)
        result["error"] = crawl_error
        return result
    except Exception as exc:  # noqa: BLE001 — фоллбэк не должен ронять вызывающий код
        return {
            "url": url,
            "final_url": url,
            "title": "",
            "markdown": "",
            "images": [],
            "source": "fallback",
            "captcha": False,
            "status_code": None,
            "error": f"{crawl_error}; фоллбэк также не сработал: {exc}",
        }
