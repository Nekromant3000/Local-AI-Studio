"""Видимое окно Chromium с постоянным профилем ./crawl4ai_profile (Вайб-шопинг).

Запускается бэкендом LAS (POST /api/search/open-browser-profile) через
``.crawl4ai_venv\\Scripts\\pythonw.exe`` — без чёрной консоли. Пользователь
вручную проходит капчу, выбирает город/ПВЗ и входит в аккаунты: cookies и
local storage остаются в том же профиле ``./crawl4ai_profile`` и работают
для фонового Crawl4AI (crawl4ai_server.py).

Окно живёт, пока пользователь его не закроет. Профиль может быть занят
фоновым обходом (crawl4ai держит user_data_dir всё время /crawl) — запуск
повторяется до 3 раз с паузой 5 с. Ошибки — в ``open_browser_profile.log``.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE_DIR = ROOT / "crawl4ai_profile"
LOG_FILE = ROOT / "open_browser_profile.log"
# Стартовая страница: маркетплейс с частой капчей (город/ПВЗ выбираются в нём).
DEFAULT_URL = "https://www.wildberries.ru/"

# pythonw.exe не имеет консоли: все сообщения — только в лог-файл.
if sys.stdout is None or sys.stderr is None:
    try:
        sys.stdout = open(os.devnull, "w")
        sys.stderr = sys.stdout
    except Exception:
        pass


def _log(text: str) -> None:
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except OSError:
        pass


def main() -> int:
    from playwright.sync_api import sync_playwright

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    # sync_playwright живёт всё время, пока открыто окно (контекст держит
    # драйвер-процесс Chromium).
    with sync_playwright() as playwright:
        # Профиль может быть временно занят фоновым Crawl4AI (один Chromium
        # на user_data_dir) — даём обходу завершиться и пробуем ещё дважды.
        context = None
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                context = playwright.chromium.launch_persistent_context(
                    str(PROFILE_DIR),
                    headless=False,
                    viewport={"width": 1280, "height": 860},
                    locale="ru-RU",
                    args=["--disable-blink-features=AutomationControlled"],
                )
                break
            except Exception as exc:  # noqa: BLE001 — профиль занят/браузер не ставился
                last_error = exc
                if attempt < 3:
                    _log(
                        f"попытка {attempt}: Chromium не стартовал ({exc}); "
                        "повтор через 5 с"
                    )
                    time.sleep(5)
        if context is None:
            _log(f"окно браузера не открыто: {last_error}")
            return 1

        try:
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(DEFAULT_URL, wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:  # noqa: BLE001 — страница может стартовать медленно
                _log(f"стартовая страница не открылась: {exc}")
            # Ждём, пока пользователь закроет все вкладки/окно.
            while context.pages:
                page = context.pages[0]
                try:
                    page.wait_for_event("close")
                except Exception:
                    break
        except Exception as exc:  # noqa: BLE001 — окно закрыто/соединение разорвано
            _log(f"сеанс браузера завершён с ошибкой: {exc}")
        finally:
            try:
                context.close()
            except Exception:
                pass
    _log("окно браузера закрыто пользователем")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
