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
Новый запуск аккуратно завершает ПРЕДЫДУЩИЙ экземпляр: PID лежит в
lock-файле ``open_browser_profile.pid``; если старый процесс ещё числится
запущенным или висит без окна после закрытия крестиком — его дерево
убивается (taskkill /F /T /PID), никакого «окно уже открыто». Ошибки — в
``open_browser_profile.log``.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE_DIR = ROOT / "crawl4ai_profile"
LOG_FILE = ROOT / "open_browser_profile.log"
# PID-lock-файл: скрипт пишет свой PID при старте и удаляет при выходе;
# новый экземпляр читает его и аккуратно завершает предыдущий (если тот
# ещё числится запущенным или висит без окна после закрытия крестиком).
PID_FILE = ROOT / "open_browser_profile.pid"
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


def _pid_running(pid: int) -> bool:
    """Жив ли процесс с таким PID (tasklist /FI "PID eq N" /FO CSV /NH).
    Русскоязычный Windows при пустом результате печатает «INFO: Нет задач…» —
    поэтому разбираем только CSV-строки, начинающиеся с кавычки."""
    if pid <= 0:
        return False
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in (result.stdout or "").splitlines():
        match = re.match(r'^"([^"]*)","(\d+)"', line.strip())
        if match and int(match.group(2)) == pid:
            return True
    return False


def _pid_image_is_python(pid: int) -> bool:
    """Фоллбэк-проверка: образ процесса с таким PID — python/pythonw
    (tasklist). Используется, когда командную строку получить не удалось."""
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in (result.stdout or "").splitlines():
        match = re.match(r'^"([^"]*)","(\d+)"', line.strip())
        if match and int(match.group(2)) == pid:
            return match.group(1).strip().lower() in ("python.exe", "pythonw.exe")
    return False


def _pid_is_this_script(pid: int) -> bool:
    """Тот ли это процесс: командная строка содержит open_browser_profile.py
    (PowerShell CIM). Защита от убийства постороннего процесса с
    переиспользованным PID (lock-файл может хранить старый номер, например
    после перезагрузки). Если CIM недоступен — фоллбэк на образ (python/
    pythonw)."""
    script = (
        "Get-CimInstance Win32_Process "
        f'-Filter "ProcessId = {pid}" | ForEach-Object {{ $_.CommandLine }}'
    )
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return _pid_image_is_python(pid)
    if result.returncode != 0:
        return _pid_image_is_python(pid)
    stdout = result.stdout or ""
    if "open_browser_profile.py" in stdout:
        return True
    if stdout.strip():
        # Командная строка получена, но это не наш скрипт — чужой процесс.
        return False
    return _pid_image_is_python(pid)


def _read_pid_file() -> int | None:
    """PID из lock-файла (None — файла нет или в нём мусор)."""
    try:
        text = PID_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        pid = int(text)
    except ValueError:
        return None
    return pid if pid > 0 else None


def _terminate_previous_instance() -> None:
    """Аккуратно завершает ПРЕДЫДУЩИЙ экземпляр скрипта, если он ещё жив
    (числится запущенным или висит без окна после закрытия крестиком):
    читаем PID из lock-файла, проверяем по командной строке, что это именно
    наш скрипт, убиваем всё дерево (taskkill /F /T /PID: pythonw →
    node-драйвер → Chromium) и ждём исчезновения процесса — иначе новое
    окно не возьмёт профиль ./crawl4ai_profile."""
    pid = _read_pid_file()
    if pid is None or pid == os.getpid():
        return
    if not _pid_running(pid):
        return
    if not _pid_is_this_script(pid):
        _log(f"PID {pid} из lock-файла — не open_browser_profile.py, игнорируем")
        return
    _log(f"предыдущий экземпляр (PID {pid}) ещё жив — завершаем его дерево")
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
    deadline = time.monotonic() + 10.0
    while _pid_running(pid):
        if time.monotonic() >= deadline:
            _log(f"предыдущий экземпляр (PID {pid}) не исчез за 10 секунд")
            break
        time.sleep(0.5)


def _write_pid_file() -> None:
    try:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass


def _remove_pid_file() -> None:
    """Удаляет lock-файл при выходе — но только если в нём НАШ PID (файл
    более нового экземпляра не трогаем)."""
    try:
        if _read_pid_file() == os.getpid():
            PID_FILE.unlink()
    except OSError:
        pass


def main() -> int:
    # Аккуратно завершаем предыдущий экземпляр (числится запущенным или
    # висит без окна после закрытия крестиком) ДО захвата профиля; lock-
    # файл с нашим PID удаляем при выходе.
    _terminate_previous_instance()
    _write_pid_file()
    try:
        return _session()
    finally:
        _remove_pid_file()


def _session() -> int:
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
                    # Анти-автоматизация: без флага --enable-automation у Chromium
                    # (по нему Wildberries/Ozon/DNS блокируют виджет выбора города
                    # и формы входа) и с отключённой blink-фичей AutomationControlled.
                    ignore_default_args=["--enable-automation"],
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

        # Анти-автоматизация: navigator.webdriver → undefined на всех страницах
        # контекста — init-скрипт выполняется до скриптов страницы, поэтому
        # Wildberries/Ozon/DNS не видят флага автоматизации.
        try:
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
        except Exception as exc:  # noqa: BLE001 — не критично: окно всё равно откроется
            _log(f"webdriver init-скрипт не добавлен: {exc}")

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
