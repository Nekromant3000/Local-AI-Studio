"""Замер жизненного цикла WBAAS-челленджа на wildberries.ru (headed Edge).

Вопрос к прогону verify_wb_fix: «Проверяем браузер» (textLen=17) — это
(а) нормальная промежуточная фаза, которая сама разрешается за N секунд (и
тогда reload-порог watchdog слишком агрессивен и рвёт решение челленджа),
или (б) реальная заморозка (IP-флаг/провал челленджа).

Свежий временный профиль, поллинг textLen/cookies/localStorage раз в секунду,
45 секунд. Логи — stdout (файл redirect'ом).

Запуск:
  .crawl4ai_venv\\Scripts\\python.exe scripts\\probe_wb_challenge_timing.py
"""

from __future__ import annotations

import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from open_browser_profile import WEBDRIVER_INIT_SCRIPT  # noqa: E402

URL = "https://wildberries.ru"
LAUNCH_KWARGS: dict = {
    "headless": False,
    "viewport": {"width": 1280, "height": 860},
    "locale": "ru-RU",
    "ignore_default_args": ["--enable-automation"],
    "args": ["--disable-blink-features=AutomationControlled"],
}

PROBE_JS = r"""
() => {
  const text = (document.body && document.body.innerText) || "";
  let ls = {};
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (/treshold|token|wbaas|guardium/i.test(k)) ls[k] = String(localStorage.getItem(k)).slice(0, 80);
    }
  } catch (e) { ls = {err: String(e)}; }
  return {
    url: location.href,
    textLen: text.length,
    textHead: text.slice(0, 120).replace(/\s+/g, " "),
    scripts: document.querySelectorAll("script[src]").length,
    ls,
  };
}
"""


def main() -> int:
    from playwright.sync_api import sync_playwright

    profile = tempfile.mkdtemp(prefix="wbtiming-")
    print(f"профиль: {profile}")
    with sync_playwright() as pw:
        channels = ["msedge", None]
        context = None
        for channel in channels:
            try:
                kwargs = dict(LAUNCH_KWARGS)
                if channel:
                    kwargs["channel"] = channel
                context = pw.chromium.launch_persistent_context(profile, **kwargs)
                print(f"браузер: {channel or 'bundled Chromium'}")
                break
            except Exception as exc:  # noqa: BLE001
                print(f"канал {channel}: {str(exc)[:120]}")
        if context is None:
            return 1
        try:
            context.add_init_script(WEBDRIVER_INIT_SCRIPT)
            page = context.pages[0] if context.pages else context.new_page()
            t0 = time.monotonic()
            try:
                page.goto(URL, wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:  # noqa: BLE001
                print(f"goto: {str(exc)[:150]}")
            print(f"[{time.monotonic() - t0:6.1f}s] goto завершён: {page.url}")
            last = None
            while time.monotonic() - t0 < 45.0:
                try:
                    probe = page.evaluate(PROBE_JS)
                except Exception as exc:  # noqa: BLE001 — редиректы
                    probe = {"err": str(exc)[:100]}
                state = (
                    probe.get("textLen"),
                    probe.get("textHead", "")[:40],
                    tuple(sorted((probe.get("ls") or {}).items())),
                )
                if state != last:
                    el = time.monotonic() - t0
                    print(f"[{el:6.1f}s] textLen={probe.get('textLen')} "
                          f"scripts={probe.get('scripts')} ls={probe.get('ls')}")
                    print(f"          head={probe.get('textHead')!r} url={probe.get('url')}")
                    last = state
                time.sleep(1.0)
            cookies = context.cookies()
            wb = [c["name"] for c in cookies if re.search(r"wbaas|guardium", c["name"], re.I)]
            print(f"итог: WB cookies в конце: {wb}")
        finally:
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
