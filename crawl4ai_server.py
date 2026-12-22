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
    browser_params.setdefault("headless", True)
    # Без persistent context user_data_dir игнорируется (каждый запрос — чистый
    # временный контекст, cookies не переживают) — принудительно включаем.
    browser_params.setdefault("use_persistent_context", True)
    crawler_params.setdefault("page_timeout", 45000)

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
