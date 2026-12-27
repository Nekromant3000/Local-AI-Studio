"""Локальный стек веб-поиска LAS: SearXNG (Docker) + Crawl4AI (локальный сервер).

* ``las-searxng`` — метасearch-движок, Docker-контейнер из ``docker-compose.yml``
  в корне проекта (JSON API: GET ``/search?format=json``);
* Crawl4AI — локальный PyPI-сервер ``crawl4ai_server.py`` в корне проекта
  (окружение ``.crawl4ai_venv``: crawl4ai + Playwright/Chromium ставятся из
  PyPI, без многогигабайтного pull образа из Docker Hub): POST ``/crawl``;
  сервер secure-by-default, как docker-вариант 0.9.x — запросы авторизуются
  заголовком ``Authorization: Bearer <CRAWL4AI_API_TOKEN>`` (значение по
  умолчанию дублируется в crawl4ai_server.py), ``GET /health`` — без авторизации.

Профиль браузера Crawl4AI (cookies / local storage) — ``./crawl4ai_profile``
в корне проекта и передаётся через ``BrowserConfig.user_data_dir`` (локальный
сервер перекрывает путь из запроса своим) — сессии между запросами и
перезапусками переживают.

Если сервисы не подняты, ``ensure_search_stack()`` один раз за процесс:
для SearXNG — выполняет ``docker compose up -d searxng`` в корне проекта и
ждёт готовности контейнера (поллинг до 12 с с шагом 0.5 с, чтобы первый
запрос в новом чате не улетал мимо холодного старта), для Crawl4AI —
запускает ``crawl4ai_server.py`` абсолютно невидимо в фоне (CREATE_NO_WINDOW:
чёрное окно консоли не всплывает, лог в ``crawl4ai_server.log``), затем
опрашивает готовность (первый запуск Chromium занимает десятки секунд; поиск
при этом не блокируется надолго: вызывающая сторона ограничивает бюджет
таймаутом).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from ..config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# ─── Адреса и токен (совпадают с crawl4ai_server.py) ─────────────────────────
SEARXNG_URL = os.getenv("LAS_SEARXNG_URL", "http://127.0.0.1:8888").rstrip("/")
CRAWL4AI_URL = os.getenv("LAS_CRAWL4AI_URL", "http://127.0.0.1:11235").rstrip("/")
CRAWL4AI_API_TOKEN = os.getenv("CRAWL4AI_API_TOKEN", "las-crawl4ai-local")
# Профиль Chromium (cookies/local storage): локальный сервер crawl4ai_server.py
# всегда использует ./crawl4ai_profile в корне проекта; путь в запросе
# (/root/.crawl4ai_profile — наследие docker-варианта контейнера) сервер
# перекрывает своим.
CRAWL4AI_PROFILE_DIR = "/root/.crawl4ai_profile"

# UA для НЕбраузерных запросов (httpx-фоллбэк, заголовки к SearXNG). Версия
# обновлена под реальный bundled Chromium .crawl4ai_venv (161): устаревший
# Chrome/131 при фактическом браузере 161 — рассогласование UA и TLS/JA3-
# отпечатка, бот-сигнал для WBAAS. Браузерный обход (Crawl4AI) user_agent
# НЕ переопределяет намеренно: настоящий браузер (системный Edge/Chromium)
# отдаёт свой родной UA, согласованный с отпечатком.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/161.0.0.0 Safari/537.36"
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
# docker compose up -d searxng выполняем максимум один раз за процесс.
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
    # Яндекс SmartCaptcha / Antibot и прочие русскоязычные щиты маркетплейсов.
    "smartcaptcha",
    "smart-captcha",
    "antibot",
    "showcaptcha",
    "введите символ с картинки",
    "подтвердите, что запросы отправляли вы",
    # Wildberries WBAAS: заморозка челленджа («Проверяем браузер») и IP-лимит
    # («Подозрительная активность») — реальные тексты страниц WBAAS.
    "проверяем браузер",
    "подозрительная активность",
)


class SearchStackError(RuntimeError):
    """Ошибка локального стека SearXNG/Crawl4AI с понятным сообщением."""


# ---------------------------------------------------------------------------
# Готовность стека и автозапуск (docker compose up -d searxng + локальный сервер)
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


def _compose_up_searxng() -> bool:
    """``docker compose up -d searxng`` в корне проекта (без окна консоли).
    True — команда завершилась с кодом 0. Ошибок не бросает."""
    try:
        result = subprocess.run(
            ["docker", "compose", "up", "-d", "searxng"],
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
                "docker compose up -d searxng завершился с кодом %d: %s",
                result.returncode,
                (result.stderr or result.stdout or "").strip()[:400],
            )
            return False
        return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Не удалось выполнить docker compose up -d searxng: %s", exc)
        return False


# Холодный старт контейнера SearXNG после ``docker compose up -d``: ждём
# готовности http://127.0.0.1:8888 поллингом до 12 секунд с шагом 0.5 с —
# самый первый запрос в новом чате не улетает мимо ещё не поднятого SearXNG.
_SEARXNG_WARMUP_SECONDS = 12.0
_SEARXNG_WARMUP_STEP = 0.5


async def _wait_searxng_ready(
    timeout_seconds: float = _SEARXNG_WARMUP_SECONDS,
    step: float = _SEARXNG_WARMUP_STEP,
) -> bool:
    """Ждёт готовности SearXNG (SEARXNG_URL, http://127.0.0.1:8888) после
    ``docker compose up -d``: опрашивает /search до ``timeout_seconds`` секунд
    с шагом ``step`` секунд. Любой HTTP-ответ — признак готовности.
    True — готов, False — не успел за отведённое время."""
    deadline = time.monotonic() + timeout_seconds
    probe = httpx.Timeout(2.0, connect=1.0)
    while True:
        try:
            async with httpx.AsyncClient(timeout=probe) as client:
                await client.get(f"{SEARXNG_URL}/search", params={"q": "ping"})
            return True
        except httpx.HTTPError:
            if time.monotonic() >= deadline:
                logger.info(
                    "SearXNG не ответил за %.0f с ожидания (холодный старт контейнера)",
                    timeout_seconds,
                )
                return False
            await asyncio.sleep(step)


# Запуск crawl4ai_server.py выполняем максимум один раз за процесс.
_local_server_started = False


def _server_python() -> str:
    """Интерпретатор локального сервера: приоритет — .crawl4ai_venv, запасной
    вариант — текущий (если crawl4ai установлен в backend\\.venv)."""
    venv_python = os.path.join(str(PROJECT_ROOT), ".crawl4ai_venv", "Scripts", "python.exe")
    if os.path.exists(venv_python):
        return venv_python
    return sys.executable


def _start_local_crawl4ai() -> bool:
    """Абсолютно невидимый фоновый запуск crawl4ai_server.py: CREATE_NO_WINDOW
    (чёрное окно консоли не всплывает), cwd — корень проекта, stdout/stderr
    в crawl4ai_server.log. True — запуск состоялся. Ошибок не бросает."""
    global _local_server_started
    if _local_server_started:
        return False
    _local_server_started = True
    server_script = os.path.join(str(PROJECT_ROOT), "crawl4ai_server.py")
    if not os.path.exists(server_script):
        logger.warning("crawl4ai_server.py не найден: %s", server_script)
        return False
    log_path = os.path.join(str(PROJECT_ROOT), "crawl4ai_server.log")
    try:
        with open(log_path, "ab") as log:
            subprocess.Popen(
                [_server_python(), server_script],
                cwd=str(PROJECT_ROOT),
                stdout=log,
                stderr=log,
                stdin=subprocess.DEVNULL,
                # CREATE_NO_WINDOW вместо DETACHED_PROCESS: сервер запускается
                # без видимой консоли и не моргает чёрным окном на экране.
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        logger.info("Локальный crawl4ai_server.py запущен (лог: %s)", log_path)
        return True
    except OSError as exc:
        logger.warning("Не удалось запустить crawl4ai_server.py: %s", exc)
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

    Порядок: (1) быстрый зонд обоих сервисов (кэш 15 с); (2) если SearXNG
    недоступен — ``docker compose up -d searxng`` (один раз за процесс) и
    ожидание его готовности поллингом до 12 с (шаг 0.5 с) — холодный старт
    контейнера не должен уводить первый запрос мимо SearXNG; если Crawl4AI
    недоступен — запуск локального crawl4ai_server.py (один раз за процесс,
    невидимо в фоне); (3) опрос готовности до ``wait_ready_seconds``.
    Возвращает ``{"searxng": bool, "crawl4ai": bool, "started": bool}``."""
    global _health_cache, _compose_up_started

    now = time.monotonic()
    if _health_cache is not None and now - _health_cache[0] < _HEALTH_TTL_SECONDS:
        _, searxng_ok, crawl4ai_ok = _health_cache
        if searxng_ok and crawl4ai_ok:
            return {"searxng": True, "crawl4ai": True, "started": False}

    searxng_ok, crawl4ai_ok = await _probe_stack()
    started = False
    if not searxng_ok and not _compose_up_started:
        _compose_up_started = True
        started = await asyncio.to_thread(_compose_up_searxng)
        if started:
            # Ждём холодного старта контейнера: до 12 с поллингом с шагом 0.5 с.
            searxng_ok = await _wait_searxng_ready()
    if not crawl4ai_ok:
        server_started = await asyncio.to_thread(_start_local_crawl4ai)
        started = started or server_started
    if started or not (searxng_ok and crawl4ai_ok):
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


def _entry_meta(entry: dict[str, Any]) -> dict[str, str]:
    """Метаданные записи SearXNG: автор/канал и дата публикации (если движок их отдал).

    SearXNG кладёт их в поля ``author`` / ``channel`` / ``publishedDate`` — для
    YouTube-роликов и свежих новостей это ключ к пониманию, ЧТО это за источник,
    даже когда заголовок Shorts состоит из двух слов.
    """
    meta: dict[str, str] = {}
    author = str(entry.get("author") or entry.get("channel") or "").strip()
    if author:
        meta["author"] = author[:120]
    published = str(entry.get("publishedDate") or "").strip()
    if published:
        meta["publishedDate"] = published[:40]
    return meta


def _normalize_searxng_results(payload: Any, limit: int) -> list[dict[str, Any]]:
    """Сырой JSON SearXNG → список ``{title, url, snippet[, author, publishedDate]}``."""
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
        item: dict[str, Any] = {
            "title": str(entry.get("title") or "").strip(),
            "url": url,
            "snippet": str(entry.get("content") or entry.get("snippet") or "").strip(),
        }
        item.update(_entry_meta(entry))
        items.append(item)
        if len(items) >= limit:
            break
    return items


async def _searxng_fetch(params: dict[str, Any]) -> Any:
    """GET /search с параметрами: JSON-ответ либо ``SearchStackError`` с понятной
    причиной (недоступность, 403 без формата json, не-JSON ответ)."""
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
        return response.json()
    except ValueError as exc:
        raise SearchStackError(
            f"SearXNG ({SEARXNG_URL}) вернул не JSON — проверьте settings.yml"
        ) from exc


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
    payload = await _searxng_fetch(params)
    return _normalize_searxng_results(payload, max(1, int(limit)))


async def searxng_media_search(query: str, category: str, limit: int = 6) -> list[dict[str, Any]]:
    """Поиск в специализированной категории SearXNG (``videos`` / ``images``).

    Отличается от ``searxng_search`` сохранением полей превью и метаданных:
    карточка ``{title, url, snippet, thumbnail, author?, publishedDate?,
    duration?}``, где ``thumbnail`` — img_src/thumbnail_src из ответа SearXNG
    (для категории images это ссылка на картинку), ``duration`` — length
    видеорезультата (секунды или «mm:ss»). Бросает ``SearchStackError`` при
    недоступности движка."""
    query = str(query or "").strip()
    if not query:
        raise SearchStackError("Пустой поисковый запрос")
    category = (category or "general").strip().lower()
    params = {"q": query, "format": "json", "categories": category}
    payload = await _searxng_fetch(params)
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
        thumbnail = str(
            entry.get("img_src")
            or entry.get("thumbnail_src")
            or entry.get("thumbnail")
            or ""
        ).strip()
        item: dict[str, Any] = {
            "title": str(entry.get("title") or "").strip(),
            "url": url,
            "snippet": str(entry.get("content") or entry.get("snippet") or "").strip(),
            "thumbnail": thumbnail,
        }
        item.update(_entry_meta(entry))
        duration = str(entry.get("length") or entry.get("duration") or "").strip()
        if duration:
            item["duration"] = duration[:16]
        items.append(item)
        if len(items) >= max(1, int(limit)):
            break
    return items


# ---------------------------------------------------------------------------
# Быстрые метаданные страницы (httpx без браузера): описание, автор/канал, дата
# ---------------------------------------------------------------------------

# Все <meta …> теги: name/property/itemprop в любом порядке рядом с content.
_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_KEY_RE = re.compile(r"(?:name|property|itemprop)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_META_VALUE_RE = re.compile(r"content\s*=\s*[\"']([^\"']*)[\"']", re.IGNORECASE)
_META_KEYS = (
    "description",
    "og:description",
    "twitter:description",
    "author",
    "article:author",
    "article:published_time",
    "og:updated_time",
    "date",
    "pubdate",
    "publish_date",
)
_META_DESCRIPTION_KEYS = ("description", "og:description", "twitter:description")
_META_PUBLISHED_KEYS = (
    "article:published_time",
    "og:updated_time",
    "date",
    "pubdate",
    "publish_date",
)

# YouTube/TikTok: в исходном HTML лежат имя канала и дата загрузки даже тогда,
# когда заголовок Shorts состоит из двух слов и trafilatura не находит текст.
_YT_CHANNEL_RES = (
    re.compile(r'"ownerChannelName"\s*:\s*"((?:\\.|[^"\\]){1,120})"'),
    re.compile(r'<span[^>]+itemprop="author"[^>]*>([^<]{1,120})</span>', re.IGNORECASE),
)
_YT_PUBLISHED_RES = (
    re.compile(r'"uploadDate"\s*:\s*"([^"]{4,40})"'),
    re.compile(r'itemprop="datePublished"[^>]*content="([^"]{4,40})"', re.IGNORECASE),
)
_TIKTOK_USER_RE = re.compile(r"tiktok\.com/@([A-Za-z0-9_.\-]{1,60})", re.IGNORECASE)
# Хэштеги из описания TikTok (теги ролика): #слово — латиница/кириллица/цифры.
_TIKTOK_HASHTAG_RE = re.compile(r"#(\w{1,60})", re.UNICODE)
# YouTube отдаёт oEmbed надёжнее всего для канонического watch-формата: ссылки
# shorts/embed/live и короче youtu.be перед запросом к oEmbed конвертируются
# в https://www.youtube.com/watch?v=<ID> (тот же ролик, точный title + author_name).
_YT_WATCH_RES = (
    re.compile(
        r"^https?://(?:www\.|m\.)?youtube\.com/(?:shorts|embed|live)/([A-Za-z0-9_-]{6,20})",
        re.IGNORECASE,
    ),
    re.compile(r"^https?://youtu\.be/([A-Za-z0-9_-]{6,20})(?:[?#/]|$)", re.IGNORECASE),
)
_HTML_ENTITIES = {
    "&amp;": "&",
    "&lt;": "<",
    "&gt;": ">",
    "&quot;": '"',
    "&#39;": "'",
    "&apos;": "'",
}


def _unescape_meta(value: str) -> str:
    """Разэкранирует выкопанные из HTML/JSON значения (\\u0026, \\", &amp;…)."""
    text = str(value or "")
    text = text.replace("\\u0026", "&").replace('\\"', '"').replace("\\/", "/")
    text = re.sub(r"&(amp|lt|gt|quot|#39|apos);", lambda m: _HTML_ENTITIES.get(m.group(0), m.group(0)), text)
    return re.sub(r"\s+", " ", text).strip()


def _pick_meta(fields: dict[str, str], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = str(fields.get(key) or "").strip()
        if value:
            return value
    return ""


def _youtube_watch_url(url: str) -> str:
    """Конвертирует shorts/embed/live-ссылку YouTube и короче youtu.be в
    канонический ``https://www.youtube.com/watch?v=<ID>`` — oEmbed отвечает на
    канонический формат стабильнее всего. Прочие ссылки — как есть."""
    text = str(url or "").strip()
    for pattern in _YT_WATCH_RES:
        match = pattern.match(text)
        if match:
            return f"https://www.youtube.com/watch?v={match.group(1)}"
    return text


def _extract_meta_fields(html: str) -> dict[str, str]:
    """description/author/publishedDate из <meta>-тегов (первое непустое побеждает)."""
    fields: dict[str, str] = {}
    for tag in _META_TAG_RE.findall(html or ""):
        key_match = _META_KEY_RE.search(tag)
        value_match = _META_VALUE_RE.search(tag)
        if not key_match or not value_match:
            continue
        key = key_match.group(1).strip().lower()
        if key not in _META_KEYS:
            continue
        value = _unescape_meta(value_match.group(1))
        if value and key not in fields:
            fields[key] = value[:600]
    return fields


async def _fetch_youtube_oembed(url: str) -> dict[str, str]:
    """YouTube oEmbed (``www.youtube.com/oembed?url=…&format=json``): заголовок
    видео и имя канала БЕЗ загрузки HTML страницы — официальный API отвечает
    быстро и не зависит от consent-стен/антиботов. Ссылки ``/shorts/<ID>``
    (и embed/live/youtu.be) конвертируются в канонический
    ``https://www.youtube.com/watch?v=<ID>`` — точное название ролика и канал
    (``author_name``) приходят мгновенно и для Shorts. Таймаут 3 с; при любом
    сбое (404 на не-видео URL, таймаут, битый JSON) — ``{}``: вызывающая
    сторона фоллбечит на regex по HTML страницы."""
    try:
        async with httpx.AsyncClient(
            timeout=3.0,
            headers={"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"},
        ) as client:
            response = await client.get(
                "https://www.youtube.com/oembed",
                params={"url": _youtube_watch_url(url), "format": "json"},
            )
            response.raise_for_status()
            data = response.json()
    except Exception as exc:  # noqa: BLE001 — best-effort метаданные
        logger.debug("oembed для %s не удался: %s", url, exc.__class__.__name__)
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, str] = {}
    # oEmbed экранирует заголовок HTML-сущностями (&amp;) — разэкранируем.
    title = _unescape_meta(str(data.get("title") or ""))[:200]
    author = _unescape_meta(str(data.get("author_name") or ""))[:120]
    if title:
        result["title"] = title
    if author:
        result["author"] = author
    return result


async def _fetch_tiktok_oembed(url: str) -> dict[str, str]:
    """TikTok oEmbed (``www.tiktok.com/oembed?url=…``) — быстрый JSON-вызов
    tiktok.com, который WAF не блокирует (в отличие от HTML-страницы ролика,
    отдающей httpx JS-челлендж «Please wait…»): точное описание видео (``title``
    — подпись с хэштегами), теги (хэштеги из описания) и имя автора
    (``author_name``). Таймаут 3 с; при любом сбое (404 на не-видео URL,
    таймаут, битый JSON) — ``{}``: вызывающая сторона фоллбечит на meta-теги
    и @nickname-regex."""
    try:
        async with httpx.AsyncClient(
            timeout=3.0,
            headers={"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"},
        ) as client:
            response = await client.get(
                "https://www.tiktok.com/oembed",
                params={"url": url},
            )
            response.raise_for_status()
            data = response.json()
    except Exception as exc:  # noqa: BLE001 — best-effort метаданные
        logger.debug("tiktok oembed для %s не удался: %s", url, exc.__class__.__name__)
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, str] = {}
    # title оEmbed — это описание (подпись) видео, часто с хэштегами.
    title = _unescape_meta(str(data.get("title") or ""))[:300]
    author = _unescape_meta(str(data.get("author_name") or ""))[:120]
    if title:
        result["title"] = title
        result["description"] = title
        tags = _TIKTOK_HASHTAG_RE.findall(title)
        if tags:
            result["tags"] = " ".join(dict.fromkeys(tags))[:200]
    if author:
        result["author"] = author
    return result


async def fetch_page_meta(url: str) -> dict[str, str]:
    """Быстрый обход страницы РАДИ МЕТАДАННЫХ (httpx, без браузера): описание,
    автор/канал и дата публикации.

    Для YouTube/TikTok дополнительно выкапывает стартовый JSON (``ownerChannelName``,
    ``uploadDate``, ``@nickname``): на этих сайтах нет читаемого текста для
    trafilatura, но meta-теги и JSON дают имя канала и суть видео — это важно
    для источников поиска с короткими заголовками. Для YouTube и TikTok первым
    делом дёргается быстрый oEmbed-эндпоинт (параллельно с загрузкой HTML):
    YouTube отдаёт оттуда точный title и канал (в т.ч. для /shorts/<ID> —
    ссылка конвертируется в watch?v=<ID>), TikTok — описание ролика, теги и
    автора; regex по HTML остаётся фоллбэком. При любом сбое возвращает ``{}``
    (или лишь данные oEmbed): метаданные строго best-effort и поиск не роняют."""
    url = str(url or "").strip()
    if not url:
        return {}
    input_host = (urlparse(url).netloc or "").lower()
    is_youtube = "youtube.com" in input_host or "youtu.be" in input_host
    is_tiktok = "tiktok.com" in input_host
    # oEmbed планируем отдельной задачей ДО загрузки HTML — оба запроса идут
    # параллельно, и медленная страница не задерживает заголовок/канал.
    if is_youtube:
        oembed_task: asyncio.Future | None = asyncio.ensure_future(_fetch_youtube_oembed(url))
    elif is_tiktok:
        oembed_task = asyncio.ensure_future(_fetch_tiktok_oembed(url))
    else:
        oembed_task = None
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            follow_redirects=True,
            headers={
                "User-Agent": BROWSER_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru,en-US;q=0.8,en;q=0.6",
            },
        ) as client:
            response = await client.get(url)
    except httpx.HTTPError as exc:
        logger.debug("fetch_page_meta: %s не удался: %s", url, exc.__class__.__name__)
        # Страница не ответила, но oEmbed мог успеть — его данных достаточно.
        return (await oembed_task) if oembed_task is not None else {}
    oembed = (await oembed_task) if oembed_task is not None else {}
    # Для метаданных хватает head + стартового JSON: gigantic HTML не читаем.
    html = (response.text or "")[:400_000]
    fields = _extract_meta_fields(html)
    result: dict[str, str] = {}
    description = _pick_meta(fields, _META_DESCRIPTION_KEYS)
    if description:
        result["description"] = description
    author = _pick_meta(fields, ("author", "article:author"))
    published = _pick_meta(fields, _META_PUBLISHED_KEYS)
    host = (urlparse(str(response.url)).netloc or "").lower()
    if "youtube.com" in host or "youtu.be" in host:
        if not author:
            author = str(oembed.get("author") or "")
        if not author:
            for pattern in _YT_CHANNEL_RES:
                match = pattern.search(html)
                if match:
                    author = _unescape_meta(match.group(1))[:120]
                    break
        if not published:
            for pattern in _YT_PUBLISHED_RES:
                match = pattern.search(html)
                if match:
                    published = match.group(1).strip()[:40]
                    break
    elif "tiktok.com" in host:
        # Автор: meta author → оEmbed author_name → @nickname из URL/HTML.
        if not author:
            author = str(oembed.get("author") or "")
        if not author:
            match = _TIKTOK_USER_RE.search(str(response.url)) or _TIKTOK_USER_RE.search(html)
            if match:
                author = "@" + match.group(1)
    if author:
        result["author"] = author[:120]
    if published:
        result["publishedDate"] = published[:40]
    if oembed.get("title"):
        result["title"] = str(oembed["title"])[:200]
    if "tiktok.com" in host:
        # WAF не пускает httpx к HTML ролика — подпись из оEmbed (title) и есть
        # описание видео; если в описании нет хэштегов — дописываем теги.
        if not result.get("description") and oembed.get("description"):
            result["description"] = str(oembed["description"])[:600]
        tags = str(oembed.get("tags") or "")
        if tags and result.get("description") and "#" not in result["description"]:
            result["description"] = (result["description"] + " " + tags)[:600]
    return result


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
    для не-примитивных полей (browser_config / crawler_config).

    Параметры браузера задаёт сам crawl4ai_server.py: headed системный Edge
    с фоллбэком на Chromium (WBAAS не пускает headless), locale="ru-RU",
    анти-автоматизация и исправленный navigator_overrider. user_agent в тело
    НЕ передаём: crawl4ai_server.py принудительно ставит пустую строку
    (родной UA браузера, согласованный с TLS/JA3-отпечатком) — дефолт
    crawl4ai 0.9.6 (Linux Chrome/158 поверх Windows/Edge) был бы бот-сигналом."""
    return {
        "urls": [url],
        "browser_config": {
            "type": "BrowserConfig",
            "params": {
                # Постоянный профиль Chromium: cookies переживают запросы.
                # Путь — наследие docker-варианта; локальный сервер
                # crawl4ai_server.py перекрывает его своим ./crawl4ai_profile.
                "user_data_dir": CRAWL4AI_PROFILE_DIR,
                # Анти-автоматизация: args запуска launch_persistent_context
                # и init-скрипт navigator.webdriver → undefined.
                # ignore_default_args=["--enable-automation"], channel (Edge),
                # locale и headless=False подставляет/перекрывает
                # crawl4ai_server.py (у BrowserConfig 0.9.x нет
                # ignore_default_args — его доставляет патч там же).
                "extra_args": ["--disable-blink-features=AutomationControlled"],
                "init_scripts": [
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                ],
            },
        },
        "crawler_config": {
            "type": "CrawlerRunConfig",
            "params": {
                "page_timeout": 45000,
                # SPA-рендер: при domcontentloaded Wildberries отдаёт ещё не
                # инициализированный скелет (город «Загружаем», пустая форма
                # входа) — ждём полной загрузки; crawl4ai_server.py добавляет
                # паузу перед снятием HTML (задержка дорисовки Angular).
                "wait_until": "load",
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
    fields = _extract_meta_fields(html)
    return {
        "url": url,
        "final_url": base,
        "title": title,
        "markdown": text,
        "images": images,
        # Исходный HTML (срезается до ~1.5 MB) — для JSON-LD schema.org/Product.
        "html": html[:1_500_000],
        "description": _pick_meta(fields, _META_DESCRIPTION_KEYS),
        "author": _pick_meta(fields, ("author", "article:author")),
        "publishedDate": _pick_meta(fields, _META_PUBLISHED_KEYS),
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
          "html": str,                # исходный HTML (~до 1.5 MB) для JSON-LD
          "description": описание страницы (meta / metadata),
          "author": автор или канал (meta author / byline),
          "publishedDate": дата публикации (meta / metadata),
          "source": "crawl4ai" | "fallback",
          "captcha": bool,            # антибот/капча обнаружена
          "status_code": int | None,
          "error": str,               # "" — если всё успешно
        }

    Если Crawl4AI недоступен (локальный сервер не поднят / crawl4ai не
    установлен в .crawl4ai_venv) или выдал капчу — безопасный фоллбэк на
    httpx + BeautifulSoup. Ошибок не бросает: сбой зафиксирован в ``error``."""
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
                    item_meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                    # Метаданные страницы: сначала metadata результата /crawl, при
                    # пустоте — meta-теги из html результата.
                    page_fields = _extract_meta_fields(str(item.get("html") or ""))
                    return {
                        "url": url,
                        "final_url": str(item.get("url") or url),
                        "title": str(item_meta.get("title") or ""),
                        "markdown": markdown,
                        "images": _extract_images(item),
                        # HTML результата /crawl — источник JSON-LD schema.org/Product.
                        "html": str(item.get("html") or "")[:1_500_000],
                        "description": str(item_meta.get("description") or "")[:600]
                        or _pick_meta(page_fields, _META_DESCRIPTION_KEYS),
                        "author": str(item_meta.get("author") or item_meta.get("byline") or "")[:120]
                        or _pick_meta(page_fields, ("author", "article:author")),
                        "publishedDate": str(
                            item_meta.get("publishedDate") or item_meta.get("date") or ""
                        )[:40]
                        or _pick_meta(page_fields, _META_PUBLISHED_KEYS),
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
            "html": "",
            "description": "",
            "author": "",
            "publishedDate": "",
            "source": "fallback",
            "captcha": False,
            "status_code": None,
            "error": f"{crawl_error}; фоллбэк также не сработал: {exc}",
        }


# ---------------------------------------------------------------------------
# Свежая лента YouTube-канала (последние видео/Shorts) для Deep Research
# ---------------------------------------------------------------------------

# YouTube-хосты, которые принимаем как страницу канала (www/m/music равноценны).
_YT_FEED_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com")
# Сегмент пути канала: /@nick, /channel/ID, /c/name, /user/name, /handle/name.
_YT_FEED_CHANNEL_RE = re.compile(
    r"^/(?:@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+|handle/[^/]+)(?:/|$)"
)
# Обходимые вкладки контента канала: Shorts и видео.
_YT_FEED_TABS = ("shorts", "videos")
# 11-символьный id видео из ссылок любого формата (shorts/watch/embed/live…).
_YT_VIDEO_ID_RE = re.compile(
    r"(?:shorts/|watch\?v=|youtu\.be/|embed/|live/|v/)([A-Za-z0-9_-]{11})"
)
# Markdown-ссылки отрендеренной Crawl4AI страницы: [заголовок](/shorts/ID |
# /watch?v=ID | абсолютный https-вариант).
_YT_MD_LINK_RE = re.compile(
    r"\[([^\]\n]{1,160})\]\("
    r"(?:https?://(?:www\.|m\.)?youtube\.com)?"
    r"(?:shorts/([A-Za-z0-9_-]{11})|watch\?v=([A-Za-z0-9_-]{11}))"
    r"[^\s)]*\)"
)
# ytInitialData статической страницы канала: JSON-блок со всеми карточками
# видео — самый лёгкий фоллбэк httpx (без браузера и без yt-dlp).
_YT_INITIAL_DATA_RE = re.compile(
    r"var\s+ytInitialData\s*=\s*(\{.*?\});\s*</script>", re.DOTALL
)

# Таймауты стратегий: yt-dlp flat-playlist обычно отвечает за 1–2 с, 20 с на
# вкладку — уже зависание; рендеринг Crawl4AI — внутренний page_timeout 45 с;
# httpx — 15 с.
_YT_FEED_TAB_TIMEOUT = 20.0
_YT_FEED_CRAWL_TIMEOUT = 60.0
_YT_FEED_HTTPX_TIMEOUT = 15.0


def _ytdlp_command() -> list[str] | None:
    """Как запустить yt-dlp: PATH → yt-dlp.exe рядом с python → -m yt_dlp."""
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    candidate = os.path.join(os.path.dirname(sys.executable), "yt-dlp.exe")
    if os.path.isfile(candidate):
        return [candidate]
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        return None
    return [sys.executable, "-m", "yt_dlp"]


def _youtube_channel_root(channel_url: str) -> str:
    """Канонический корень канала ``https://www.youtube.com/<сегмент>``
    (``/@nick``, ``/channel/ID``, ``/c/…``, ``/user/…``, ``/handle/…``).
    Хвостовые вкладки (``/videos``, ``/shorts``, ``/streams``, ``/featured``)
    и query отбрасываются. Пустая строка — URL не является страницей канала
    (голый ``youtube.com``, watch-ссылка, чужой сайт)."""
    text = str(channel_url or "").strip()
    if not text:
        return ""
    candidate = text if "//" in text else f"https://{text}"
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return ""
    host = (parsed.netloc or "").lower().partition(":")[0]
    if host not in _YT_FEED_HOSTS:
        return ""
    match = _YT_FEED_CHANNEL_RE.match(parsed.path or "")
    if not match:
        return ""
    return f"https://www.youtube.com/{match.group(0).strip('/')}"


def _flat_playlist_entries_sync(root: str, tab: str, limit: int) -> list[dict[str, Any]]:
    """``yt-dlp --flat-playlist --dump-json`` по вкладке канала → нормализованные
    элементы ``{title, url, type, channel}``. Синхронный subprocess.run:
    вызывающая сторона оборачивает в ``asyncio.to_thread``. Без браузера:
    чистый JSON за 1–2 с. Нет yt-dlp / сбой / ненулевой код возврата — ``[]``."""
    cmd = _ytdlp_command()
    if not cmd:
        return []
    cmd += [
        "--flat-playlist",
        "--dump-json",
        "--no-warnings",
        "--playlist-end",
        str(limit),
        f"{root}/{tab}",
    ]
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": _YT_FEED_TAB_TIMEOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(cmd, **kwargs)
    except (OSError, subprocess.SubprocessError):
        logger.debug("yt-dlp %s/%s не запустился или завис по таймауту", root, tab)
        return []
    if result.returncode != 0:
        logger.debug("yt-dlp %s/%s: код возврата %d", root, tab, result.returncode)
        return []
    items: list[dict[str, Any]] = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        video_id = str(payload.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            id_match = _YT_VIDEO_ID_RE.search(str(payload.get("url") or ""))
            video_id = id_match.group(1) if id_match else ""
        if not video_id:
            continue
        duration = payload.get("duration")
        # Shorts-вкладка всегда даёт Short; во вкладке видео — короткое видео
        # (≤90 с) тоже считаем Short (лента Shorts дублируется там реже).
        is_short = tab == "shorts" or (
            isinstance(duration, (int, float))
            and not isinstance(duration, bool)
            and duration <= 90
        )
        channel = _unescape_meta(
            str(payload.get("playlist_channel") or payload.get("playlist_uploader_id") or "")
        )[:120]
        title = _unescape_meta(str(payload.get("title") or ""))[:160]
        items.append(
            {
                "title": title or video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "type": "Short" if is_short else "Video",
                "channel": channel,
            }
        )
    return items


async def _crawl4ai_tab_items(root: str, tab: str, limit: int) -> list[dict[str, Any]]:
    """Crawl4AI рендерит вкладку канала → из markdown выковыриваем ссылки
    ``/shorts/ID`` и ``/watch?v=ID`` с заголовками (``[заголовок](href)``).
    Приоритет заголовка — текст анкор-ссылки; при пустом — id видео."""
    try:
        page = await crawl4ai_fetch(f"{root}/{tab}")
    except Exception as exc:  # noqa: BLE001 — best-effort извлечение
        logger.debug("Crawl4AI %s/%s: %s", root, tab, exc.__class__.__name__)
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in _YT_MD_LINK_RE.finditer(str(page.get("markdown") or "")):
        video_id = match.group(2) or match.group(3)
        if not video_id or video_id in seen:
            continue
        seen.add(video_id)
        title = _unescape_meta(match.group(1))[:160]
        items.append(
            {
                "title": title or video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "type": "Short" if match.group(2) else "Video",
                "channel": str(page.get("author") or "")[:120],
            }
        )
        if len(items) >= limit:
            break
    return items


def _initialdata_items(html: str, limit: int) -> list[dict[str, Any]]:
    """Карточки видео из ``ytInitialData`` статического HTML (фоллбэк httpx
    без браузера): ``shortsLockupViewModel`` — Shorts; ``lockupViewModel``
    (новая разметка) и ``videoRenderer`` (старая) — видео."""
    match = _YT_INITIAL_DATA_RE.search(html or "")
    if not match:
        return []
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(video_id: str, title: str, is_short: bool) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) or video_id in seen:
            return
        if len(items) >= limit:
            return
        seen.add(video_id)
        items.append(
            {
                "title": _unescape_meta(title)[:160] or video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "type": "Short" if is_short else "Video",
                "channel": "",
            }
        )

    def walk(node: Any) -> None:
        if len(items) >= limit:
            return
        if isinstance(node, dict):
            shorts = node.get("shortsLockupViewModel")
            if isinstance(shorts, dict):
                primary = (shorts.get("overlayMetadata") or {}).get("primaryText") or {}
                endpoint = (
                    ((shorts.get("onTap") or {}).get("innertubeCommand") or {}).get("reelWatchEndpoint")
                ) or {}
                add(
                    str(endpoint.get("videoId") or ""),
                    str(primary.get("content") or ""),
                    True,
                )
            lockup = node.get("lockupViewModel")
            if isinstance(lockup, dict):
                endpoint = (
                    ((lockup.get("onTap") or {}).get("innertubeCommand") or {}).get("watchEndpoint")
                ) or {}
                title_box = (
                    (lockup.get("metadata") or {})
                    .get("lockupMetadataViewModel", {})
                    .get("title", {})
                ) or {}
                add(
                    str(lockup.get("contentId") or endpoint.get("videoId") or ""),
                    str(title_box.get("content") or ""),
                    False,
                )
            renderer = node.get("videoRenderer")
            if isinstance(renderer, dict):
                runs = (renderer.get("title") or {}).get("runs") or []
                add(
                    str(renderer.get("videoId") or ""),
                    "".join(str(run.get("text") or "") for run in runs),
                    False,
                )
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return items


async def _httpx_tab_items(root: str, tab: str, limit: int) -> list[dict[str, Any]]:
    """httpx + статический HTML: лёгкий фоллбэк, когда yt-dlp и Crawl4AI оба
    не сработали. YouTube отдаёт ``ytInitialData`` голому httpx (без cookies
    и JS-рендеринга)."""
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(_YT_FEED_HTTPX_TIMEOUT, connect=6.0),
            follow_redirects=True,
            headers=headers,
        ) as client:
            response = await client.get(f"{root}/{tab}")
    except httpx.HTTPError:
        logger.debug("httpx %s/%s не ответил", root, tab)
        return []
    if response.status_code >= 400:
        return []
    return _initialdata_items(response.text, limit)


async def _yt_dlp_feed_batch(root: str, per_tab: int) -> list[list[dict[str, Any]]]:
    """Стратегия 1: yt-dlp flat-playlist по вкладкам /shorts и /videos
    ПАРАЛЛЕЛЬНО (asyncio.to_thread на каждую)."""
    results = await asyncio.wait_for(
        asyncio.gather(
            *(
                asyncio.to_thread(_flat_playlist_entries_sync, root, tab, per_tab)
                for tab in _YT_FEED_TABS
            ),
            return_exceptions=True,
        ),
        timeout=_YT_FEED_TAB_TIMEOUT + 5.0,
    )
    return [result for result in results if isinstance(result, list)]


async def _crawl4ai_feed_batch(root: str, per_tab: int) -> list[list[dict[str, Any]]]:
    """Стратегия 2: рендеринг обеих вкладок канала через Crawl4AI (параллельно)."""
    results = await asyncio.wait_for(
        asyncio.gather(
            *(_crawl4ai_tab_items(root, tab, per_tab) for tab in _YT_FEED_TABS),
            return_exceptions=True,
        ),
        timeout=_YT_FEED_CRAWL_TIMEOUT,
    )
    return [result for result in results if isinstance(result, list)]


async def _httpx_feed_batch(root: str, per_tab: int) -> list[list[dict[str, Any]]]:
    """Стратегия 3: httpx + ytInitialData по обеим вкладкам (параллельно)."""
    results = await asyncio.wait_for(
        asyncio.gather(
            *(_httpx_tab_items(root, tab, per_tab) for tab in _YT_FEED_TABS),
            return_exceptions=True,
        ),
        timeout=_YT_FEED_HTTPX_TIMEOUT + 5.0,
    )
    return [result for result in results if isinstance(result, list)]


def _merge_feed_items(
    batches: list[list[dict[str, Any]]], limit: int
) -> list[dict[str, str]]:
    """Склеивает батчи стратегий (Shorts-вкладка идёт первой): дедупликация
    по URL и обрезка до limit элементов."""
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for batch in batches:
        for item in batch:
            url = str(item.get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            merged.append(item)
            if len(merged) >= limit:
                return merged
    return merged


async def fetch_youtube_channel_feed(channel_url: str, limit: int = 30) -> list[dict[str, str]]:
    """Свежие видео и Shorts YouTube-канала — «зайти внутрь» канала для
    Deep Research.

    ``channel_url`` — любая ссылка на страницу канала (``/@nick``,
    ``/channel/ID``, ``/c/…``, ``/user/…``, ``/handle/…``; хвостовые вкладки
    ``/videos``, ``/shorts``, ``/streams`` допустимы). Стратегии обхода
    (первая успешная побеждает):

    1. ``yt-dlp --flat-playlist --dump-json`` по вкладкам ``/shorts`` и
       ``/videos`` (параллельно) — чистый JSON за 1–2 с без браузера;
    2. рендеринг обеих вкладок через Crawl4AI — ссылки с заголовками из
       markdown;
    3. httpx + ``ytInitialData`` из статического HTML (лёгкий фоллбэк).

    Возвращает компактный список (Shorts первыми, дедуп по id видео, ≤ limit):
    ``[{"title": …, "url": "https://www.youtube.com/watch?v=…",
    "type": "Short" | "Video", "channel": …}, …]`` — по заголовкам модель
    найдёт релевантный теме ролик, даже если тот ещё не проиндексирован
    поисковиками. URL не канала (голый ``youtube.com``, watch-ссылка, чужой
    сайт) или провал всех трёх стратегий — ``[]``: исключений не бросает."""
    root = _youtube_channel_root(channel_url)
    if not root:
        logger.debug("YouTube channel feed: %s — не URL канала", channel_url)
        return []
    limit = max(5, min(int(limit or 30), 60))
    per_tab = (limit + 1) // 2
    for strategy in (_yt_dlp_feed_batch, _crawl4ai_feed_batch, _httpx_feed_batch):
        try:
            batches = await strategy(root, per_tab)
        except Exception as exc:  # noqa: BLE001 — лента best-effort
            logger.debug(
                "YouTube channel feed %s: %s не сработала: %s",
                root, strategy.__name__, exc,
            )
            batches = []
        merged = _merge_feed_items(batches, limit)
        if merged:
            logger.info(
                "YouTube channel feed %s: %d элементов (%s)",
                root, len(merged), strategy.__name__,
            )
            return merged
    logger.debug("YouTube channel feed %s: ничего не найдено", root)
    return []


async def fetch_youtube_video_oembed(url: str) -> dict[str, str]:
    """Публичный YouTube oEmbed: ``{"title", "author"}`` для ссылки на видео/
    Short. Тонкая обёртка над ``_fetch_youtube_oembed`` (канонический watch-
    формат, таймаут 3 с, при сбое ``{}``) — для обогащения свежих элементов
    ленты канала в Deep Research (точный заголовок + имя канала)."""
    return await _fetch_youtube_oembed(url)


# ---------------------------------------------------------------------------
# Вайб-шопинг (Этап 1): карточки товаров, домены площадок, детект капчи
# ---------------------------------------------------------------------------

# Площадки для фильтра «Площадки» (настройки shopScope):
# «Ритейл с гарантией» и «Маркетплейсы»; «Везде (Авто)» — объединение.
SHOP_RETAIL_DOMAINS = (
    "dns-shop.ru",
    "citilink.ru",
    "mvideo.ru",
    "eldorado.ru",
    "re-store.ru",
)
SHOP_MARKETPLACE_DOMAINS = (
    "wildberries.ru",
    "ozon.ru",
    "market.yandex.ru",
)

# Естественные (брендовые) названия площадок для компактных запросов: цепочка
# из нескольких операторов ``site:`` заставляет движки SearXNG отдавать ноль
# результатов (или мусор вида главных страниц), а слова «DNS Ситилинк» —
# наоборот, стабильно выдают товарные страницы (проверено на локальном стеке).
# re-store.ru намеренно без имени — узнаваемого короткого названия нет.
SHOP_NATURAL_NAMES = {
    "dns-shop.ru": "DNS",
    "citilink.ru": "Ситилинк",
    "mvideo.ru": "М.Видео",
    "eldorado.ru": "Эльдорадо",
    "wildberries.ru": "Wildberries",
    "ozon.ru": "Ozon",
    "market.yandex.ru": "Яндекс Маркет",
}

# Бренды маркетплейсов: продавец с таким именем — «официал» площадки.
_MARKETPLACE_BRANDS = ("wildberries", "wb", "ozon", "озон", "яндекс", "yandex market")

_JSONLD_RE = re.compile(
    r"<script[^>]+type\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_META_OG_RE = re.compile(
    r"<meta[^>]+(?:property|name)\s*=\s*[\"']"
    r"(og:[a-z0-9:_-]+|product:[a-z0-9:_-]+|twitter:image)[\"'][^>]*?"
    r"content\s*=\s*[\"']([^\"']*)[\"']",
    re.IGNORECASE,
)
# Логотипы/иконки/плейсхолдеры — не главное фото товара.
_LOGO_IMAGE_RE = re.compile(
    r"logo|icon|sprite|favicon|badge|button|avatar|placeholder|pixel|1x1",
    re.IGNORECASE,
)
_PRICE_TEXT_RE = re.compile(r"(\d[\d\s\u00a0]{2,})\s*(?:₽|руб\.?)", re.IGNORECASE)
_RATING_TEXT_RE = re.compile(r"([0-5][.,]\d)\s*(?:/5|из 5|★|звезд)")
_DELIVERY_LINE_RE = re.compile(r"^[^\n]*доставк[^\n]*$", re.IGNORECASE | re.MULTILINE)
# Этап 3: таблица характеристик со страницы (best-effort «если извлечена»).
_SPEC_ROW_RE = re.compile(r"^\|(.+)\|\s*$")
# Строка, где «имя» — сервисный элемент/цена/отзывы, а не характеристика товара.
_SPEC_NAME_STOP_RE = re.compile(
    r"^(?:цен\w*|стоимост\w*|price|купить|заказать|корзин\w*|оформить|"
    r"доставк\w*|отзыв\w*|комментари\w*|похожие|аналог\w*|сравнени\w*|"
    r"карточк\w*|описани\w*|характеристик\w*|параметр\w*|overview|summary|"
    r"about|item|product|sku)\b",
    re.IGNORECASE,
)
_SPEC_PRICE_RE = re.compile(r"\d[\d\s\u00a0]{2,}\s*(?:₽|руб)", re.IGNORECASE)


def shop_scope_domains(scope: str) -> tuple[str, ...]:
    """Список доменов фильтра площадок: ``retail`` / ``marketplaces`` / ``all``."""
    normalized = str(scope or "").strip().lower()
    if normalized == "retail":
        return SHOP_RETAIL_DOMAINS
    if normalized == "marketplaces":
        return SHOP_MARKETPLACE_DOMAINS
    return SHOP_RETAIL_DOMAINS + SHOP_MARKETPLACE_DOMAINS


def _shop_domain(url: str) -> str:
    """Чистый домен без «www.» и порта: ``dns-shop.ru``, ``market.yandex.ru``."""
    host = urlparse(str(url or "")).netloc.lower()
    host = host.rsplit("@", 1)[-1].split(":", 1)[0]
    return host[4:] if host.startswith("www.") else host


def shop_matches_scope(url: str, scope: str) -> bool:
    """URL принадлежит площадке из фильтра (совпадение домена или поддомена)?"""
    domain = _shop_domain(url)
    if not domain:
        return False
    return any(
        domain == allowed or domain.endswith("." + allowed)
        for allowed in shop_scope_domains(scope)
    )


def shop_scope_natural_names(scope: str, limit: int = 3) -> list[str]:
    """Естественные названия площадок фильтра (до ``limit`` штук).

    Для ``all``/``retail`` — «DNS», «Ситилинк», «М.Видео»; для ``marketplaces``
    — «Wildberries», «Ozon», «Яндекс Маркет». Домены без имени (re-store.ru)
    пропускаются."""
    names = [
        SHOP_NATURAL_NAMES[domain]
        for domain in shop_scope_domains(scope)
        if domain in SHOP_NATURAL_NAMES
    ]
    return names[: max(1, int(limit))]


# Оператор ``site:<домен>`` где бы то ни было в запросе (регистр не важен).
_SITE_OPERATOR_RE = re.compile(r"\bsite:[^\s]+", re.IGNORECASE)


def strip_site_operators(query: str) -> str:
    """Убрать из запроса все операторы ``site:`` и нормализовать пробелы."""
    return " ".join(_SITE_OPERATOR_RE.sub(" ", str(query or "")).split())


def _results_match_domains(results: list[dict[str, Any]], domains: tuple[str, ...]) -> bool:
    """Среди результатов есть хоть один с доменом из ``domains``?"""
    for item in results:
        domain = _shop_domain(str(item.get("url") or ""))
        if any(domain == allowed or domain.endswith("." + allowed) for allowed in domains):
            return True
    return False


async def searxng_search_with_fallback(
    query: str,
    categories: str = "general",
    limit: int = 8,
    domains: tuple[str, ...] | list[str] | None = None,
) -> list[dict[str, Any]]:
    """Поиск SearXNG с автоматическим повтором БЕЗ ``site:`` — «никогда не 0».

    Цепочка из нескольких операторов ``site:`` даёт движкам ноль результатов
    (или мусор): если в запросе есть ``site:`` и выдача пуста — либо при
    переданных ``domains`` в ней нет ни одной ссылки на эти домены, — тот же
    запрос повторяется без операторов. Если повтор тоже безрезультатен,
    возвращается первоначальная выдача. Ошибки движка не маскируются:
    ``SearchStackError`` первого вызова уходит вызывающей стороне как обычно."""
    query = str(query or "").strip()
    results = await searxng_search(query, categories=categories, limit=limit)
    if not _SITE_OPERATOR_RE.search(query):
        return results
    allowed = tuple(domains or ())
    if results and (not allowed or _results_match_domains(results, allowed)):
        return results
    plain = strip_site_operators(query)
    if not plain or plain.casefold() == query.casefold():
        return results
    logger.debug("SearXNG: «%.80s» не дал выдачи по домену — повтор без site:", query)
    try:
        fallback = await searxng_search(plain, categories=categories, limit=limit)
    except SearchStackError:
        return results
    return fallback or results


def _to_price(value: Any) -> float | None:
    """Цена из JSON-LD/meta/текста: «27189», «27 189,00 ₽» → float (или None)."""
    text = re.sub(r"[\s\u00a0]+", "", str(value or ""))
    text = re.sub(r"[^0-9.,]", "", text)
    if not text:
        return None
    # Запятая — десятичный разделитель; точка — разделитель тысяч («27.189»)
    # либо десятичный («27189.0»): решает последний разделитель в строке.
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        price = float(text)
    except ValueError:
        return None
    return price if 0 < price < 100_000_000 else None


def _to_rating(value: Any) -> float | None:
    """Оценка «4.8» / «4,8» (шкала 1–5) → float или None."""
    try:
        rating = float(str(value or "").replace(",", "."))
    except ValueError:
        return None
    return round(rating, 1) if 0 < rating <= 5 else None


def _availability_in_stock(value: Any) -> bool | None:
    """schema.org/availability → наличие товара (True / False / None)."""
    text = str(value or "").lower()
    if not text:
        return None
    if "instock" in text or "avail" in text:
        return True
    if "outofstock" in text or "soldout" in text or "preorder" in text:
        return False
    return None


def _iter_jsonld_products(html: str) -> list[dict[str, Any]]:
    """Все schema.org/Product из ``<script type="application/ld+json">``
    (включая вложенные в ``@graph`` и массивы). Невалидный JSON пропускается."""
    products: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        node_type = node.get("@type")
        types = node_type if isinstance(node_type, list) else [node_type]
        if any(str(item).lower() == "product" for item in types if item):
            products.append(node)
        for key in ("@graph", "mainEntity", "itemListElement", "item"):
            if key in node:
                _walk(node[key])

    for match in _JSONLD_RE.finditer(html or ""):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            _walk(json.loads(raw))
        except (ValueError, TypeError):
            continue
    return products


def _jsonld_images(node: dict[str, Any]) -> list[str]:
    """image из JSON-LD Product: строка, объект {url|contentUrl} или список."""
    images = node.get("image")
    if isinstance(images, str):
        return [images] if images.strip() else []
    if isinstance(images, dict):
        url = str(images.get("url") or images.get("contentUrl") or "").strip()
        return [url] if url else []
    if isinstance(images, list):
        result: list[str] = []
        for item in images:
            if isinstance(item, str) and item.strip():
                result.append(item.strip())
            elif isinstance(item, dict):
                url = str(item.get("url") or item.get("contentUrl") or "").strip()
                if url:
                    result.append(url)
        return result
    return []


def _jsonld_offers(node: dict[str, Any]) -> list[dict[str, Any]]:
    """offers из JSON-LD Product: объект или список Offer-объектов."""
    offers = node.get("offers")
    if isinstance(offers, dict):
        return [offers]
    if isinstance(offers, list):
        return [item for item in offers if isinstance(item, dict)]
    return []


def _pick_product_image(candidates: list[str]) -> str:
    """Главное фото: первый http-кандидат без логотипов/иконок/svg."""
    for src in candidates:
        src = str(src or "").strip()
        if not src.startswith("http"):
            continue
        low = src.lower()
        if _LOGO_IMAGE_RE.search(low) or low.endswith(".svg") or ".svg?" in low:
            continue
        return src
    return ""


def _extract_spec_pairs(markdown: str, limit: int = 15) -> list[dict[str, str]]:
    """Этап 3: характеристики товара из markdown-таблицы страницы — строки
    «имя | значение» (блоки «Характеристики» DNS/Ситилинка, карточки ТТХ
    маркетплейсов).

    Best-effort: обходим первые 2000 строк, берём двухколоночные строки, где
    слева короткое имя характеристики (не цена, не сервисная ссылка, не
    разделитель таблицы). Не найдено → ``[]``: ТЗ допускает характеристики
    «если извлечена»."""
    pairs: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in str(markdown or "").splitlines()[:2000]:
        match = _SPEC_ROW_RE.match(line.strip())
        if not match:
            continue
        cells = [cell.strip() for cell in match.group(1).split("|")]
        if len(cells) != 2:
            continue
        name, value = cells
        if not name or not value or len(name) > 60 or len(value) > 160:
            continue
        # Разделитель «|---|---|» и строки с ценами/ссылками — не характеристики.
        if set(name) <= set("-: ") or set(value) <= set("-: "):
            continue
        if (
            _SPEC_NAME_STOP_RE.match(name)
            or _SPEC_PRICE_RE.search(name)
            or _SPEC_PRICE_RE.search(value)
            or "](http" in name
            or "](http" in value
        ):
            continue
        key = re.sub(r"\s+", " ", name).lower()
        if key in seen:
            continue
        seen.add(key)
        pairs.append({"name": name, "value": value})
        if len(pairs) >= limit:
            break
    return pairs


def extract_product_card(
    url: str,
    markdown: str = "",
    html: str = "",
    media: list[str] | None = None,
) -> dict[str, Any] | None:
    """Карточка товара со страницы: JSON-LD (schema.org/Product) → OpenGraph →
    текст Markdown.

    Поля карточки::

        {"title", "url", "price" (₽), "image" (главное фото без логотипов/иконок),
         "marketplace" (чистый домен), "seller_name", "seller_badge"
         («Офиц. магазин / Ритейл» | «Офиц. магазин» | «Сторонний продавец»),
         "rating", "reviews_count", "in_stock", "delivery_info",
         "reviews_sample" (до 5 отзывов: author/rating/text/date),
         "specs" (характеристики из таблицы страницы: [{name, value}],
         best-effort — «если извлечена»)}

    Возвращает ``None``, если страница не похожа на товар (нет ни заголовка,
    ни цены). Не бросает исключений."""
    url = str(url or "").strip()
    html = str(html or "")
    markdown = str(markdown or "")
    domain = _shop_domain(url)

    title = ""
    price: float | None = None
    rating: float | None = None
    reviews_count: int | None = None
    in_stock: bool | None = None
    seller_name = ""
    image_candidates: list[str] = []
    reviews_sample: list[dict[str, Any]] = []

    # 1) JSON-LD schema.org/Product — самый полный источник.
    product = next(iter(_iter_jsonld_products(html)), None)
    if product:
        title = str(product.get("name") or "").strip()
        for offer in _jsonld_offers(product):
            if price is None:
                price = _to_price(offer.get("price") or offer.get("lowPrice"))
            if in_stock is None:
                in_stock = _availability_in_stock(offer.get("availability"))
            if not seller_name:
                seller = offer.get("seller")
                if isinstance(seller, dict):
                    seller_name = str(seller.get("name") or "").strip()
                elif isinstance(seller, str):
                    seller_name = seller.strip()
        image_candidates.extend(_jsonld_images(product))
        aggregate = product.get("aggregateRating")
        if isinstance(aggregate, dict):
            rating = _to_rating(aggregate.get("ratingValue"))
            # reviewCount часто приходит строкой («1234») — приводим к int.
            count = aggregate.get("reviewCount") or aggregate.get("ratingCount")
            if isinstance(count, str) and count.strip().isdigit():
                reviews_count = int(count.strip())
            elif isinstance(count, (int, float)) and not isinstance(count, bool):
                reviews_count = int(count)
        review = product.get("review")
        reviews = review if isinstance(review, list) else ([review] if isinstance(review, dict) else [])
        for item in reviews[:5]:
            if not isinstance(item, dict):
                continue
            author = item.get("author")
            author_name = author.get("name") if isinstance(author, dict) else str(author or "")
            rating_value = item.get("reviewRating")
            stars = rating_value.get("ratingValue") if isinstance(rating_value, dict) else item.get("ratingValue")
            entry = {
                "author": str(author_name or "").strip()[:80],
                "rating": _to_rating(stars),
                "text": str(item.get("reviewBody") or "").strip()[:300],
                "date": str(item.get("datePublished") or "").strip()[:10],
            }
            if entry["text"] or entry["rating"]:
                reviews_sample.append(entry)

    # 2) OpenGraph / meta-теги — фоллбэк для заголовка/фото/цены.
    og: dict[str, str] = {}
    for match in _META_OG_RE.finditer(html):
        key = match.group(1).lower()
        if key not in og:
            og[key] = _unescape_meta(match.group(2))
    title = title or str(og.get("og:title") or "").strip()
    if not image_candidates:
        image_candidates.append(str(og.get("og:image") or ""))
    if price is None:
        price = _to_price(og.get("product:price:amount") or og.get("og:price:amount"))

    # 3) Текст страницы (markdown) — имя товара, цена, рейтинг, доставка.
    if not title:
        for line in markdown.splitlines():
            line = line.strip("#*-> \t").strip()
            if len(line) >= 12:
                title = line[:160]
                break
    head_text = markdown[:20000]
    if price is None:
        match = _PRICE_TEXT_RE.search(head_text)
        if match:
            price = _to_price(match.group(1))
    if rating is None:
        match = _RATING_TEXT_RE.search(head_text)
        if match:
            rating = _to_rating(match.group(1))
    delivery_info = ""
    match = _DELIVERY_LINE_RE.search(head_text)
    if match:
        delivery_info = re.sub(r"\s+", " ", match.group(0)).strip()[:160]
    # Этап 3: таблица характеристик со страницы (best-effort, «если извлечена»).
    specs = _extract_spec_pairs(markdown)

    # Картинки страницы (media.images обхода) — последний приоритет фото.
    image_candidates.extend(str(src) for src in (media or []) if str(src or "").strip())

    if not title and price is None:
        return None

    # Бейдж продавца: ритейл-сайт — «Офиц. магазин / Ритейл»; на маркетплейсе
    # продавец-площадка (или неизвестный) — «Офиц. магазин», чужой — «Сторонний
    # продавец»; на прочих сайтах бейдж не ставим.
    seller_badge = ""
    if shop_matches_scope(url, "retail"):
        seller_badge = "Офиц. магазин / Ритейл"
    elif shop_matches_scope(url, "marketplaces"):
        seller_l = seller_name.lower()
        own = any(brand in seller_l for brand in _MARKETPLACE_BRANDS)
        seller_badge = "Офиц. магазин" if (not seller_name or own) else "Сторонний продавец"

    card: dict[str, Any] = {
        "title": (title or domain or url)[:200],
        "url": url,
        "marketplace": domain,
    }
    if price is not None:
        card["price"] = round(price, 2)
    image = _pick_product_image(image_candidates)
    if image:
        card["image"] = image
    if seller_name:
        card["seller_name"] = seller_name[:120]
    if seller_badge:
        card["seller_badge"] = seller_badge
    if rating is not None:
        card["rating"] = rating
    if reviews_count is not None:
        card["reviews_count"] = reviews_count
    if in_stock is not None:
        card["in_stock"] = in_stock
    if delivery_info:
        card["delivery_info"] = delivery_info
    if reviews_sample:
        card["reviews_sample"] = reviews_sample[:5]
    if specs:
        card["specs"] = specs
    return card

