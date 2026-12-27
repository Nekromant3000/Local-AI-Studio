"""Локальный API-сервер Crawl4AI для Local AI Studio.

Лёгкая альтернатива контейнеру las-crawl4ai из docker-compose.yml: пакет
crawl4ai (PyPI) + Playwright/Chromium ставятся в .crawl4ai_venv напрямую,
без многогигабайтного pull образа из Docker Hub.

API совместим с сервером crawl4ai 0.9.x, с которым общается
``backend/app/services/searxng_crawl.py`` (crawl4ai_fetch):

* ``GET /health``  — проверка живости, без авторизации;
* ``POST /crawl``  — заголовок ``Authorization: Bearer <CRAWL4AI_API_TOKEN>``,
  тело ``{"urls": [...], "browser_config": {"type": ..., "params": {...}},
  "crawler_config": {...}}``;
  ответ ``{"results": [ {url, success, status_code, markdown, html,
  metadata: {title}, media: {images: [{src, ...}]}, error_message} ]}``.

Профиль Chromium (cookies/local storage) постоянный: ``./crawl4ai_profile``
в корне проекта (та же директория, что раньше монтировалась в контейнер),
user_data_dir из запроса всегда перекрывается этим путём — сессии переживают
перезапуски сервера.

Режим обхода — headed системный Edge (``channel="msedge"``, фоллбэк — bundled
Chromium): headless-режим Wildberries (WBAAS) и другие анти-боты не пропускают
(498-челлендж + IP-лимит), во время обхода окно браузера появляется на рабочем
столе. Переключается env-переменными ``LAS_CRAWL4AI_CHANNEL`` /
``LAS_CRAWL4AI_HEADLESS`` (см. ниже). Родной User-Agent браузера (crawl4ai
по умолчанию подставляет Linux Chrome/158 — бот-сигнал) и ожидание рендера
SPA (``wait_until="load"`` + пауза ``delay_before_return_html``, иначе
виджеты остаются скелетом «Загружаем») настраиваются env-переменными
``LAS_CRAWL4AI_RENDER_WAIT`` / ``LAS_CRAWL4AI_RENDER_DELAY``.

Запуск (вручную или автоматически через ensure_search_stack()):
    .crawl4ai_venv\\Scripts\\python.exe crawl4ai_server.py
"""

from __future__ import annotations

import asyncio
import inspect
import os
import sys
from pathlib import Path
from typing import Any

# Консоль Windows (cp866/cp1251) не печатает спецсимволы из логов — utf-8.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from fastapi import FastAPI, HTTPException, Request

ROOT = Path(__file__).resolve().parent
PROFILE_DIR = str(ROOT / "crawl4ai_profile")
HOST = os.getenv("LAS_CRAWL4AI_HOST", "127.0.0.1")
PORT = int(os.getenv("LAS_CRAWL4AI_PORT", "11235"))
API_TOKEN = os.getenv("CRAWL4AI_API_TOKEN", "las-crawl4ai-local")

# Анти-автоматизация и выбор браузера: Wildberries (WBAAS), Ozon и DNS
# блокируют виджет выбора города и формы входа по флагу автоматизации Chromium
# и по headless-режиму (диагностика: scripts/diag_wb_render.py — headless
# получает HTTP 498-челлендж и IP-лимит «Подозрительная активность», headed
# браузер челлендж решает штатно). Поэтому каждый запуск
# launch_persistent_context получает:
#   * ignore_default_args=["--enable-automation"] — без флага --enable-automation;
#   * args=["--disable-blink-features=AutomationControlled"] — отключённая blink-фича;
#   * context.add_init_script(WEBDRIVER_INIT_SCRIPT) — navigator.webdriver → undefined;
#   * channel=системный Edge — настоящий системный TLS/JA3-отпечаток и кодеки
#     (при недоступности Edge патч повторяет запуск на bundled Chromium);
#   * locale="ru-RU" — русский navigator.languages/Accept-Language;
#   * headless=False по умолчанию — headed-режим: на рабочем столе во время
#     обхода на мгновение появляется окно браузера (LAS_CRAWL4AI_HEADLESS=1
#     возвращает headless ценом анти-бот блоков).
# Первые два пункта crawl4ai 0.9.x пропускает через BrowserConfig
# (extra_args/init_scripts); channel/locale/ignore_default_args его
# persistent-context ветка ЗАБРАСЫВАЕТ при запуске — доставляются патчем ниже.
# Третий пункт (navigator_overrider от magic=True) патчится отдельно:
# оригинал подсовывает бот-сигналы (plugins=[1,2,3,4,5], languages=["en-US","en"]).
WEBDRIVER_INIT_SCRIPT = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
ANTI_AUTOMATION_ARGS = ["--disable-blink-features=AutomationControlled"]
_IGNORED_DEFAULT_ARGS = ["--enable-automation"]
# Канал системного браузера (пустая строка — bundled Chromium Playwright).
BROWSER_CHANNEL = os.getenv("LAS_CRAWL4AI_CHANNEL", "msedge").strip() or None
# Headless по умолчанию выключен: WBAAS и другие анти-боты не пускают headless.
HEADLESS_DEFAULT = (
    os.getenv("LAS_CRAWL4AI_HEADLESS", "0").strip().lower()
    in ("1", "true", "yes", "on")
)
# Ожидание рендера SPA: при wait_until="domcontentloaded" Wildberries/Ozon/ДНС
# отдают ещё не отрендеренный скелет (виджет города «Загружаем», пустая форма
# входа) — Angular-приложение дорисовывает контент позже. Ждём полной загрузки
# страницы + паузу перед снятием HTML. Явные значения запроса приоритетнее
# (кроме domcontentloaded — он принудительно повышается до RENDER_WAIT_UNTIL).
RENDER_WAIT_UNTIL = os.getenv("LAS_CRAWL4AI_RENDER_WAIT", "load").strip() or "load"
RENDER_DELAY_SECONDS = float(os.getenv("LAS_CRAWL4AI_RENDER_DELAY", "4"))
_playwright_patched = False
_overrider_patched = False

# Исправленная замена navigator_overrider.js из crawl4ai (инжектится при
# magic=True). Оригинал — бот-сигнал для анти-ботов: navigator.plugins →
# [1,2,3,4,5] (числа вместо PluginArray), navigator.languages → ["en-US","en"]
# (стирает ru-RU), window.chrome подменяется пустой оболочкой (у настоящего
# браузера chrome.runtime-full). WBAAS читает ровно эти свойства. Оставляем
# только безобидные части: permissions.query (настоящий браузер отвечает на
# notifications) и document.hidden/visibilityState (страница выглядит видимой,
# даже если окно свёрнуто/перекрыто). navigator.webdriver → undefined уже
# доставляется init_scripts из BrowserConfig.
_NAVIGATOR_OVERRIDER_FIXED = """// LAS-фикс navigator_overrider (см. комментарий в crawl4ai_server.py)
const originalQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (parameters) =>
    parameters.name === "notifications"
        ? Promise.resolve({ state: Notification.permission })
        : originalQuery(parameters);
Object.defineProperty(document, "hidden", {
    get: () => false,
});
Object.defineProperty(document, "visibilityState", {
    get: () => "visible",
});
"""


def _patch_playwright_launch() -> None:
    """Единоразовый патч ``playwright.async_api.BrowserType.launch_persistent_context``:
    persistent-context ветка crawl4ai 0.9.x (browser_manager.py) не передаёт
    в запуск ``channel``, ``locale`` и ``ignore_default_args`` (поля BrowserConfig
    она забрасывает), поэтому на класс навешиваем:
      * ignore_default_args=["--enable-automation"] — анти-автоматизация;
      * channel=BROWSER_CHANNEL — системный Edge; если недоступен, патч
        повторяет запуск без channel (bundled Chromium);
      * locale="ru-RU" — русский navigator.languages/Accept-Language.
    Идемпотентен; при отсутствии playwright молча выходим (crawl4ai сам
    сообщит об ошибке установки)."""
    global _playwright_patched
    if _playwright_patched:
        return
    _playwright_patched = True
    try:
        from playwright.async_api import BrowserType
    except ImportError:
        return
    original = BrowserType.launch_persistent_context
    if getattr(original, "_las_patch", False):
        return

    async def _launch_persistent_context(self, *args, **kwargs):
        ignored = list(kwargs.get("ignore_default_args") or [])
        for flag in _IGNORED_DEFAULT_ARGS:
            if flag not in ignored:
                ignored.append(flag)
        kwargs["ignore_default_args"] = ignored
        kwargs.setdefault("locale", "ru-RU")
        if BROWSER_CHANNEL and not kwargs.get("channel"):
            kwargs["channel"] = BROWSER_CHANNEL
        try:
            return await original(self, *args, **kwargs)
        except Exception:
            # Системный браузер недоступен (Edge не установлен/повреждён) —
            # повторяем запуск на bundled Chromium. Если ошибка была не из-за
            # канала, она проявится на повторном вызове.
            if kwargs.get("channel"):
                kwargs.pop("channel")
                return await original(self, *args, **kwargs)
            raise

    _launch_persistent_context._las_patch = True
    BrowserType.launch_persistent_context = _launch_persistent_context


def _patch_crawl4ai_overrider() -> None:
    """Патч ``load_js_script`` у crawl4ai: для "navigator_overrider" отдать
    исправленную версию _NAVIGATOR_OVERRIDER_FIXED (без бот-сигналов).
    browser_manager и async_crawler_strategy импортируют имя в свои модули —
    патчим оба. Вызывать после импорта crawl4ai. Идемпотентен."""
    global _overrider_patched
    if _overrider_patched:
        return
    try:
        import crawl4ai.async_crawler_strategy as _acs
        import crawl4ai.browser_manager as _bm
        from crawl4ai.js_snippet import load_js_script as _original_load
    except ImportError:
        return
    _overrider_patched = True

    def _load_js_script(name: str):
        if name == "navigator_overrider":
            return _NAVIGATOR_OVERRIDER_FIXED
        return _original_load(name)

    _load_js_script._las_fixed = True
    for module in (_bm, _acs):
        if not getattr(module.load_js_script, "_las_fixed", False):
            module.load_js_script = _load_js_script


app = FastAPI(title="LAS Crawl4AI (local)", docs_url=None, redoc_url=None)

# Профиль Chromium не терпит одновременного доступа из нескольких процессов,
# поэтому обходы сериализуем одним глобальным локом.
_crawl_lock = asyncio.Lock()


def _import_crawl4ai() -> tuple[type, type, type]:
    """Импорт дорогой (подтягивает playwright) — откладываем до первого /crawl,
    чтобы /health отвечал даже без установленного crawl4ai."""
    try:
        from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig
    except ImportError as exc:  # pragma: no cover
        raise HTTPException(
            status_code=500,
            detail=(
                "crawl4ai не установлен: .crawl4ai_venv\\Scripts\\python.exe "
                f"-m pip install crawl4ai && playwright install chromium ({exc})"
            ),
        ) from exc
    return AsyncWebCrawler, BrowserConfig, CrawlerRunConfig


def _adapt(model: type, params: dict[str, Any]) -> dict[str, Any]:
    """Отбрасывает параметры, неизвестные установленной версии crawl4ai
    (контракт 0.9.x может немного отличаться от пиковской версии)."""
    fields = getattr(model, "model_fields", None)  # pydantic v2
    if fields is not None:
        return {key: value for key, value in params.items() if key in fields}
    try:
        allowed = set(inspect.signature(model).parameters)
    except (TypeError, ValueError):  # pragma: no cover
        return dict(params)
    return {key: value for key, value in params.items() if key in allowed}


def _markdown_to_json(markdown: Any) -> Any:
    """markdown результата → str либо {raw_markdown, generated_markdown}
    (клиент _extract_markdown понимает обе формы)."""
    if markdown is None:
        return ""
    if isinstance(markdown, str):
        # Подкласс str (StringCompatibleMarkdown 0.9.x) обязательно сворачиваем
        # в обычный str: FastAPI/pydantic сериализует неизвестные подклассы
        # строки в ответе как {} (проверено TestClient).
        return str(markdown)
    if isinstance(markdown, dict):
        return {
            "raw_markdown": str(markdown.get("raw_markdown") or ""),
            "generated_markdown": str(markdown.get("generated_markdown") or ""),
        }
    raw = getattr(markdown, "raw_markdown", None)
    generated = getattr(markdown, "generated_markdown", None)
    if raw is None and generated is None:
        return str(markdown)
    return {
        "raw_markdown": str(raw or ""),
        "generated_markdown": str(generated or ""),
    }


def _metadata_title(metadata: Any) -> str:
    if isinstance(metadata, dict):
        return str(metadata.get("title") or "")
    return str(getattr(metadata, "title", "") or "")


def _images_to_json(media: Any) -> dict[str, list[dict[str, str]]]:
    """media.images → [{"src": ...}, ...] (клиенту достаточно src)."""
    images = getattr(media, "images", None)
    if images is None and isinstance(media, dict):
        images = media.get("images")
    result: list[dict[str, str]] = []
    for image in images or []:
        if isinstance(image, dict):
            src = str(image.get("src") or "")
            alt = str(image.get("alt") or "")
            title = str(image.get("title") or "")
        else:
            src = str(getattr(image, "src", "") or "")
            alt = str(getattr(image, "alt", "") or "")
            title = str(getattr(image, "title", "") or "")
        if src:
            result.append({"src": src, "alt": alt, "title": title})
    return {"images": result}


def _serialize(result: Any, fallback_url: str) -> dict[str, Any]:
    """CrawlerResult → plain-dict (только str/int/bool/list/dict/None)."""
    return {
        "url": str(getattr(result, "url", "") or fallback_url),
        "success": bool(getattr(result, "success", True)),
        "status_code": getattr(result, "status_code", None),
        "error_message": str(getattr(result, "error_message", "") or ""),
        "html": str(getattr(result, "html", "") or ""),
        "markdown": _markdown_to_json(getattr(result, "markdown", "")),
        "metadata": {"title": _metadata_title(getattr(result, "metadata", None))},
        "media": _images_to_json(getattr(result, "media", None)),
    }


@app.get("/health")
async def health() -> dict[str, Any]:
    """Живость сервера — без авторизации (совпадает с контейнерным /health)."""
    info: dict[str, Any] = {"status": "ok", "server": "las-local-crawl4ai", "profile": PROFILE_DIR}
    try:
        import crawl4ai

        ver = getattr(crawl4ai, "__version__", None)
        # 0.9.x: __version__ — модуль со строкой __version__ внутри; в более
        # старых версиях это была обычная строка — поддерживаем оба варианта.
        if not isinstance(ver, str):
            ver = getattr(ver, "__version__", None)
        info["crawl4ai"] = str(ver or "unknown")
    except ImportError:
        info["crawl4ai"] = "unavailable"
    return info


@app.post("/crawl")
async def crawl(request: Request) -> dict[str, Any]:
    auth = request.headers.get("authorization", "")
    if API_TOKEN and auth != f"Bearer {API_TOKEN}":
        raise HTTPException(status_code=401, detail="invalid API token")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="expected JSON object")

    urls = payload.get("urls")
    if not isinstance(urls, list) or not urls:
        single = payload.get("url")
        urls = [single] if single else []
    if not urls:
        raise HTTPException(status_code=400, detail="urls is empty")

    browser_block = payload.get("browser_config") or {}
    crawler_block = payload.get("crawler_config") or {}
    browser_params = dict(browser_block.get("params") or {}) if isinstance(browser_block, dict) else {}
    crawler_params = dict(crawler_block.get("params") or {}) if isinstance(crawler_block, dict) else {}

    AsyncWebCrawler, BrowserConfig, CrawlerRunConfig = _import_crawl4ai()

    # Профиль всегда локальный и постоянный: путь из запроса (в docker-варианте
    # /root/.crawl4ai_profile) перекрываем directory ./crawl4ai_profile.
    browser_params.pop("user_data_dir", None)
    browser_params["user_data_dir"] = PROFILE_DIR
    # Headed по умолчанию: WBAAS (Wildberries) и другие анти-боты не пускают
    # headless (498-челлендж + IP-лимит «Подозрительная активность») — окно
    # браузера на мгновение появляется на рабочем столе во время обхода.
    # LAS_CRAWL4AI_HEADLESS=1 возвращает headless (см. HEADLESS_DEFAULT).
    browser_params.setdefault("headless", HEADLESS_DEFAULT)
    # Без persistent context user_data_dir игнорируется (каждый запрос — чистый
    # временный контекст, cookies не переживают) — принудительно включаем.
    browser_params.setdefault("use_persistent_context", True)
    # crawl4ai 0.9.6 поставляет BrowserConfig.user_agent=DEFAULT_USER_AGENT —
    # Linux Chrome/158. Без этого сетевые запросы уходили с UA, не совпадающим
    # ни с ОС (Windows), ни с браузером (Edge 159 / Chromium 161): UA↔TLS/JA3
    # ↔client-hints рассогласование — бот-сигнал для WBAAS. Пустая строка —
    # «оставить родной UA браузера» (crawl4ai в этом случае не подставляет ни
    # user_agent, ни sec-ch-ua — см. browser_manager.setup_context).
    browser_params.setdefault("user_agent", "")
    crawler_params.setdefault("page_timeout", 45000)
    # Рендер SPA: domcontentloaded (дефолт и значение из запроса) снимает
    # скелет до инициализации Angular-приложения — принудительно ждём полной
    # загрузки + паузу, чтобы виджеты (город, формы входа) успели отрисоваться.
    if crawler_params.get("wait_until") in (None, "domcontentloaded"):
        crawler_params["wait_until"] = RENDER_WAIT_UNTIL
    crawler_params.setdefault("delay_before_return_html", RENDER_DELAY_SECONDS)

    # Анти-автоматизация (Wildberries/Ozon/DNS не блокируют виджеты и формы
    # входа по флагу автоматизации): args запуска и init-скрипт navigator.webdriver
    # добавляем в BrowserConfig (crawl4ai 0.9.x пропускает оба поля), а
    # ignore_default_args=["--enable-automation"], channel (системный Edge) и
    # locale="ru-RU" доставляет патч Playwright (persistent-context ветка
    # crawl4ai эти поля забрасывает). Существующие значения запроса сохраняем.
    _patch_playwright_launch()
    # navigator_overrider от magic=True подсовывает бот-сигналы (plugins
    # числами, languages en-US) — подменяем исправленной версией.
    _patch_crawl4ai_overrider()
    extra_args = list(browser_params.get("extra_args") or [])
    for flag in ANTI_AUTOMATION_ARGS:
        if flag not in extra_args:
            extra_args.append(flag)
    browser_params["extra_args"] = extra_args
    init_scripts = list(browser_params.get("init_scripts") or [])
    if WEBDRIVER_INIT_SCRIPT not in init_scripts:
        init_scripts.append(WEBDRIVER_INIT_SCRIPT)
    browser_params["init_scripts"] = init_scripts

    browser = BrowserConfig(**_adapt(BrowserConfig, browser_params))
    run_config = CrawlerRunConfig(**_adapt(CrawlerRunConfig, crawler_params))

    results: list[dict[str, Any]] = []
    async with _crawl_lock:
        async with AsyncWebCrawler(config=browser) as crawler:
            for url in urls:
                container = await crawler.arun(url=str(url), config=run_config)
                # arun() возвращает CrawlResultContainer: в 0.9.x поля .results
                # у него нет — контейнер проксирует атрибуты первого
                # CrawlResult через __getattr__, поэтому сериализуем контейнер
                # как есть (ветка else), а список .results поддерживаем на
                # случай других версий.
                inner = getattr(container, "results", None)
                if isinstance(inner, list) and inner:
                    for result in inner:
                        results.append(_serialize(result, str(url)))
                else:
                    results.append(_serialize(container, str(url)))
    return {"results": results}


def main() -> None:
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT, log_level="info")


if __name__ == "__main__":
    main()
