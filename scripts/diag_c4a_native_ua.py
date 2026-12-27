"""Проверка: при BrowserConfig.user_agent="" браузер отдаёт родной UA.

Сравнивает navigator.userAgent/navigator.languages в двух прогонах:
  1) user_agent="" (как теперь ставит crawl4ai_server.py) — ожидается родной
     UA запущенного браузера (bundled Chromium, Windows);
  2) user_agent=дефолт BrowserConfig (Linux Chrome/158 из crawl4ai 0.9.6).

Запуск:
    .crawl4ai_venv\\Scripts\\python.exe scripts\\diag_c4a_native_ua.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig  # noqa: E402


async def _probe(user_agent: str | None, label: str) -> None:
    profile = tempfile.mkdtemp(prefix="c4a-ua-")
    kwargs: dict = {"use_persistent_context": True, "headless": True,
                    "user_data_dir": profile}
    if user_agent is not None:
        # None в пробе = параметр не передавать вовсе (дефолт BrowserConfig).
        kwargs["user_agent"] = user_agent
    cfg = BrowserConfig(**kwargs)
    async with AsyncWebCrawler(config=cfg) as crawler:
        await crawler.arun(url="https://example.com",
                           config=CrawlerRunConfig(delay_before_return_html=0.5))
        bm = crawler.crawler_strategy.browser_manager
        pages = getattr(bm.default_context, "pages", [])
        if not pages:
            print(f"{label}: нет открытых страниц")
            return
        ua = await pages[0].evaluate("navigator.userAgent")
        langs = await pages[0].evaluate("navigator.languages")
        print(f"{label}: UA={ua} languages={langs}")


async def main() -> None:
    from crawl4ai.user_agent_generator import DEFAULT_USER_AGENT
    print(f"DEFAULT_USER_AGENT crawl4ai: {DEFAULT_USER_AGENT}")
    await _probe("", "user_agent=''      ->")
    await _probe(None, "user_agent=None(дефолт BrowserConfig) ->")


if __name__ == "__main__":
    asyncio.run(main())
