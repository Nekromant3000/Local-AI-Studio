"""Диагностика browser-пути crawl4ai: запускается ли браузер при конфиге /crawl.

Повторяет конфиг, который crawl4ai_server.py строит для BrowserConfig
(use_persistent_context=True, user_data_dir, extra_args, init_scripts),
но в отдельный временный профиль и headless (чтобы диагностика была тихой).
Логирует вызовы launch_persistent_context / new_page / goto и тайминги.

Запуск:
    .crawl4ai_venv\\Scripts\\python.exe scripts\\diag_c4a_browser_path.py [url]
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

T0 = time.perf_counter()


def _log(msg: str) -> None:
    print(f"[+{time.perf_counter() - T0:7.2f}s] {msg}", flush=True)


# --- Трассировка запуска браузера ДО импорта crawl4ai -----------------------
from playwright.async_api import BrowserType, Page

_orig_lpc = BrowserType.launch_persistent_context


async def _lpc(*args, **kwargs):
    _log(f"launch_persistent_context ВЫЗВАН: profile={args[0] if args else '?'} "
         f"headless={kwargs.get('headless')} channel={kwargs.get('channel')} "
         f"args={kwargs.get('args')}")
    t = time.perf_counter()
    ctx = await _orig_lpc(*args, **kwargs)
    _log(f"launch_persistent_context завершён за {time.perf_counter() - t:.2f}s")
    return ctx


BrowserType.launch_persistent_context = _lpc

_orig_launch = BrowserType.launch


async def _launch(*args, **kwargs):
    _log(f"BrowserType.launch ВЫЗВАН (не persistent!): headless={kwargs.get('headless')}")
    t = time.perf_counter()
    browser = await _orig_launch(*args, **kwargs)
    _log(f"BrowserType.launch завершён за {time.perf_counter() - t:.2f}s")
    return browser


BrowserType.launch = _launch

_orig_goto = Page.goto


async def _goto(self, url, *args, **kwargs):
    _log(f"page.goto({url})")
    t = time.perf_counter()
    resp = await _orig_goto(self, url, *args, **kwargs)
    _log(f"page.goto завершён за {time.perf_counter() - t:.2f}s "
         f"status={getattr(resp, 'status', None)}")
    return resp


Page.goto = _goto

from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig  # noqa: E402

PROFILE = os.path.join(os.environ.get("TEMP", "."), "c4a_diag_profile")
URL = sys.argv[1] if len(sys.argv) > 1 else "https://example.com"


async def main() -> None:
    cfg = BrowserConfig(
        use_persistent_context=True,
        headless=True,  # диагностика тихая; сервер ходит headed
        user_data_dir=PROFILE,
        extra_args=["--disable-blink-features=AutomationControlled"],
        init_scripts=["Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"],
    )
    _log(f"BrowserConfig: persistent={cfg.use_persistent_context} "
         f"managed={cfg.use_managed_browser} mode={getattr(cfg, 'browser_mode', '?')} "
         f"cdp_url={cfg.cdp_url!r} headless={cfg.headless}")

    t = time.perf_counter()
    async with AsyncWebCrawler(config=cfg) as crawler:
        _log(f"AsyncWebCrawler.__aenter__ завершён за {time.perf_counter() - t:.2f}s")
        bm = crawler.crawler_strategy.browser_manager
        _log(f"browser_manager: browser={bm.browser} default_context={bm.default_context} "
             f"_launched_persistent={bm._launched_persistent}")

        t = time.perf_counter()
        result = await crawler.arun(url=URL, config=CrawlerRunConfig(page_timeout=45000))
        _log(f"arun завершён за {time.perf_counter() - t:.2f}s "
             f"success={result.success} status={result.status_code} "
             f"html_len={len(result.html or '')}")
        _log(f"стратегия: {type(crawler.crawler_strategy).__name__}")


if __name__ == "__main__":
    asyncio.run(main())
