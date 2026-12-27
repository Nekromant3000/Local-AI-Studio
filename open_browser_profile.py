"""Видимое окно Chromium с постоянным профилем ./crawl4ai_profile (Вайб-шопинг).

Запускается бэкендом LAS (POST /api/search/open-browser-profile) через
``.crawl4ai_venv\\Scripts\\pythonw.exe`` — без чёрной консоли. На стартовой
локальной странице (``browser_start.html`` рядом со скриптом) — крупные
кнопки быстрого перехода в DNS / Ситилинк / М.Видео / Ozon / Wildberries /
Яндекс Маркет: пользователь вручную проходит капчу, выбирает город/ПВЗ и
входит в аккаунты, а cookies и local storage остаются в том же профиле
``./crawl4ai_profile`` и работают для фонового Crawl4AI (crawl4ai_server.py).

Окно живёт до тех пор, пока пользователь не закроет его крестиком (никакого
раннего авто-таймаута); безопасный верхний предел — 15 минут (защита от
процесса-сироты). Профиль может быть занят фоновым обходом (crawl4ai держит
user_data_dir всё время /crawl) — запуск повторяется до 3 раз с паузой 5 с.
Ошибки — в ``open_browser_profile.log``.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE_DIR = ROOT / "crawl4ai_profile"
LOG_FILE = ROOT / "open_browser_profile.log"
# Стартовая страница: локальный HTML с крупными кнопками быстрого перехода
# во все магазины/маркетплейсы (рядом со скриптом). Нет файла — фоллбэк на
# Wildberries (старое поведение).
START_PAGE = ROOT / "browser_start.html"
FALLBACK_URL = "https://www.wildberries.ru/"
# Безопасный верхний предел жизни окна (секунды): если пользователь не закрыл
# окно за 15 минут — закрываем сами, чтобы процесс-сирота не висел вечно.
MAX_SESSION_SECONDS = 15 * 60
# Опрос состояния окна (живо/закрыто): раз в секунду.
_POLL_SECONDS = 1.0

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
            start_url = START_PAGE.as_uri() if START_PAGE.is_file() else FALLBACK_URL
            try:
                page.goto(start_url, wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:  # noqa: BLE001 — страница может стартовать медленно
                _log(f"стартовая страница не открылась: {exc}")
            # Окно живёт, пока пользователь не закроет его крестиком: никакого
            # раннего авто-таймаута — только безопасный верхний предел
            # MAX_SESSION_SECONDS. Пока вкладка(ы) открыты и соединение с
            # браузером живо, просто ждём (опрос раз в секунду).
            deadline = time.monotonic() + MAX_SESSION_SECONDS
            closed_by_user = False
            while True:
                try:
                    if not context.pages:
                        closed_by_user = True
                        break
                except Exception:
                    # Соединение с браузером разорвано / окно закрыто извне.
                    break
                if time.monotonic() >= deadline:
                    _log(
                        f"окно проработало {MAX_SESSION_SECONDS // 60} минут — "
                        "закрывается автоматически (безопасный верхний предел)"
                    )
                    break
                time.sleep(_POLL_SECONDS)
            if closed_by_user:
                _log("окно браузера закрыто пользователем")
        except Exception as exc:  # noqa: BLE001 — окно закрыто/соединение разорвано
            _log(f"сеанс браузера завершён с ошибкой: {exc}")
        finally:
            try:
                context.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
