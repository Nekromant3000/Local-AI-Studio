"""Диагностика POST /crawl живого crawl4ai_server: тайминг + содержимое.

Отправляет ровно тот payload, что строит backend searxng_crawl._crawl_payload,
и печатает: длительность, success/status, длину markdown, наличие маркеров
 skeletons/антибота («Загружаем», «Подозрительная активность», «Проверяем
браузер») и первые 400 символов текста.

Запуск:
    .crawl4ai_venv\\Scripts\\python.exe scripts\\diag_c4a_server_crawl.py [url]
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import httpx  # noqa: E402

URL_DEFAULT = "https://wildberries.ru"
CRAWL4AI_URL = "http://127.0.0.1:11235"
TOKEN = "las-crawl4ai-local"

PAYLOAD = {
    "urls": None,  # подставляется ниже
    "browser_config": {
        "type": "BrowserConfig",
        "params": {
            "user_data_dir": "/root/.crawl4ai_profile",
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
            "wait_until": "domcontentloaded",
            "magic": True,
            "cache_mode": "bypass",
        },
    },
}

MARKERS = (
    "загружаем",
    "подозрительная активность",
    "проверяем браузер",
    "доступ ограничен",
    "captcha",
)


async def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else URL_DEFAULT
    payload = json.loads(json.dumps(PAYLOAD))  # глубокая копия
    payload["urls"] = [url]

    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=5.0)) as client:
        resp = await client.post(
            f"{CRAWL4AI_URL}/crawl",
            json=payload,
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    elapsed = time.perf_counter() - t0
    print(f"HTTP {resp.status_code} за {elapsed:.2f}s")
    if resp.status_code != 200:
        print(resp.text[:2000])
        return

    data = resp.json()
    out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scratch")
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.join(out_dir, "c4a_server_result")
    with open(stem + ".md", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2))
    for item in data.get("results", []):
        with open(stem + ".html", "w", encoding="utf-8") as fh:
            fh.write(str(item.get("html") or ""))
    for item in data.get("results", []):
        md = item.get("markdown")
        if isinstance(md, dict):
            md = md.get("raw_markdown") or md.get("generated_markdown") or ""
        md = str(md or "")
        html = str(item.get("html") or "")
        low = md.lower()
        found = [m for m in MARKERS if m in low]
        print(f"url={item.get('url')} success={item.get('success')} "
              f"status={item.get('status_code')} md_len={len(md)} html_len={len(html)}")
        print(f"title={item.get('metadata', {}).get('title')!r}")
        print(f"маркеры: {found or 'нет'}")
        print(f"error={item.get('error_message')!r}")
        print("--- первые 400 символов markdown ---")
        print(md[:400])


if __name__ == "__main__":
    asyncio.run(main())
