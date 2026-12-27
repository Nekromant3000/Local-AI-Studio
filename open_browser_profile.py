"""Видимое окно Chromium/Edge с постоянным профилем ./crawl4ai_profile
(Вайб-шопинг).

Запускается бэкендом LAS (POST /api/search/open-browser-profile) через
``.crawl4ai_venv\\Scripts\\pythonw.exe`` — без чёрной консоли. На стартовой
локальной странице (``browser_start.html`` рядом со скриптом) — крупные
кнопки быстрого перехода в DNS / Ситилинк / М.Видео / Ozon / Wildberries /
Яндекс Маркет: пользователь вручную проходит капчу, выбирает город/ПВЗ и
входит в аккаунты, а cookies и local storage остаются в том же профиле
``./crawl4ai_profile`` и работают для фонового Crawl4AI (crawl4ai_server.py).

Браузер: системный Microsoft Edge (``channel="msedge"`` — настоящий системный
TLS/JA3-отпечаток, системные сертификаты и кодеки; анти-бот Wildberries WBAAS
доверяет такому браузеру больше, чем bundled Chromium — диагностика:
``scripts/diag_wb_render.py``), при недоступности Edge — bundled Chromium.

Перед открытием стартовой страницы выборочно удаляются протухшие
анти-бот cookies Wildberries (x_wbaas_token / x_guardium_token): если
предыдущий headless-обход не прошёл челлендж WBAAS, протухший токен в
профиле замораживает виджет выбора города на «Загружаем» и форму входа —
куки сессии (логин/корзина) при этом не затрагиваются. Для страниц WB есть
watchdog: пустая страница (HTTP 429 на чанках id.wb.ru) автоматически
перезагружается — после reload чанки берутся из HTTP-кэша и лимит 429 не
срабатывает. Челлендж WBAAS («Проверяем браузер», proof-of-work на десятки
секунд) НЕ перезагружаем — он разрешается сам, а reload рвёт его вычисление.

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

# ── Канал браузера ───────────────────────────────────────────────────────────
# Системный Microsoft Edge (channel="msedge") — первый выбор: настоящий
# системный TLS/JA3-отпечаток, системные сертификаты и кодеки. Google Chrome
# на машине не установлен, поэтому системный канал — только Edge. Edge не
# найден — bundled Chromium Playwright.
_EDGE_PATHS = (
    Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    Path(os.environ.get("LOCALAPPDATA", r"C:\Users\Default\AppData\Local"))
    / "Microsoft" / "Edge" / "Application" / "msedge.exe",
)
BROWSER_CHANNEL = "msedge" if any(p.is_file() for p in _EDGE_PATHS) else None

# ── Очистка анти-бот cookies Wildberries (WBAAS/Guardium) ────────────────────
# WBAAS оставляет в профиле токены x_wbaas_token / x_guardium_token. Если
# предыдущий headless-обход (фоновый Crawl4AI) не прошёл челлендж, протухший
# токен замораживает виджет выбора города на «Загружаем» и форму входа.
# При старте окна выборочно удаляем ТОЛЬКО анти-бот cookies доменов WB —
# cookies сессии пользователя (логин, корзина) не затрагиваются. Пороги
# попыток в localStorage (x_*_token_treshold) привязаны к временному окну
# (3 попытки / 60 с) и исткают сами — их не трогаем.
WB_ANTIBOT_COOKIE_RE = re.compile(
    r"x_wbaas_token|x_guardium_token|guardium_challenge", re.IGNORECASE
)
WB_COOKIE_DOMAIN_RE = re.compile(r"wildberries\.ru|wb\.ru", re.IGNORECASE)

# ── Watchdog пустых страниц WB ───────────────────────────────────────────────
# При холодной загрузке Wildberries страница может быть пуста: чанки Angular
# получили HTTP 429 (id.wb.ru — «Не удалось инициализировать приложение»,
# текст 0). Пользователь смотрит в скелетон. Если страница WB пуста
# EMPTY_PAGE_AFTER секунд — авто-перезагрузка (до _MAX_RELOADS раз): после
# reload чанки берутся из HTTP-кэша и лимит 429 не срабатывает (проверено —
# второй заход id.wb.ru рендерит форму входа).
#
# ВАЖНО: «Проверяем браузер» — это НЕ пустая страница, а штатный челлендж
# WBAAS с proof-of-work (localStorage session-pow-token-attempts): вычисление
# занимает десятки секунд (замер: ~40 с, scripts/probe_wb_challenge_timing.py)
# и само разрешается загрузкой страницы. Reload во время челленджа РВЁТ
# вычисление PoW и сжигает лимит попыток (3 попытки / 60 с, *_treshold) —
# виджет виснет навсегда. Поэтому челлендж не считаем пустотой и не
# перезагружаем, пока он не висит дольше CHALLENGE_STUCK_SECONDS.
WB_URL_RE = re.compile(r"wildberries\.ru|wb\.ru", re.IGNORECASE)
WB_CHALLENGE_RE = re.compile(r"проверяем браузер", re.IGNORECASE)
EMPTY_TEXT_LEN = 30  # порог пустоты: текст короче — страница не отрендерена
EMPTY_PAGE_AFTER_SECONDS = 10.0
# Челлендж WBAAS (PoW) живёт десятки секунд — перезагружаем только если он
# явно завис.
CHALLENGE_STUCK_SECONDS = 90.0
_MAX_RELOADS = 3

# Анти-автоматизация: init-скрипт navigator.webdriver → undefined (выполняется
# до скриптов страницы — Wildberries/Ozon/DNS не видят флага автоматизации).
WEBDRIVER_INIT_SCRIPT = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
)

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


def _clean_wb_antibot_cookies(context) -> None:
    """Выборочно удаляет протухшие анти-бот cookies Wildberries (WBAAS/
    Guardium) из постоянного профиля — см. комментарий к WB_ANTIBOT_COOKIE_RE.
    Cookies сессии (логин, корзина) не затрагиваются. Ошибки не фатальны:
    окно откроется в любом случае."""
    try:
        stale = [
            cookie
            for cookie in context.cookies()
            if WB_ANTIBOT_COOKIE_RE.search(cookie.get("name") or "")
            and WB_COOKIE_DOMAIN_RE.search(cookie.get("domain") or "")
        ]
        if stale:
            context.clear_cookies(
                name=WB_ANTIBOT_COOKIE_RE, domain=WB_COOKIE_DOMAIN_RE
            )
            _log(
                "удалены протухшие WB анти-бот cookies: "
                + ", ".join(sorted({cookie.get("name", "?") for cookie in stale}))
            )
    except Exception as exc:  # noqa: BLE001
        _log(f"очистка WB cookies пропущена: {exc}")


def _watchdog_page(
    page,
    empty_since: dict[int, float],
    challenge_since: dict[int, float],
    reloads: dict[int, int],
    now: float,
) -> None:
    """Watchdog страниц Wildberries — см. комментарий к WB_CHALLENGE_RE.

    * Пустая страница (innerText короче EMPTY_TEXT_LEN и это не челлендж —
      HTTP 429 на чанках): после EMPTY_PAGE_AFTER_SECONDS перезагружаем
      (до _MAX_RELOADS раз) — чанки после reload берутся из HTTP-кэша.
    * Челлендж «Проверяем браузер» (proof-of-work): НЕ перезагружаем — он
      разрешается сам за десятки секунд; reload сорвал бы вычисление. Если
      висит дольше CHALLENGE_STUCK_SECONDS — один перезапуск челленджа.
    Любая ошибка evaluate (навигация/закрытие вкладки) — просто пропускаем
    тик: пользовательские страницы не трогаем."""
    try:
        url = page.url or ""
        if not WB_URL_RE.search(url):
            empty_since.pop(id(page), None)
            challenge_since.pop(id(page), None)
            return
        state = page.evaluate(
            "() => { const t = (document.body && document.body.innerText)"
            " || \"\"; return {len: t.length, challenge:"
            " /Проверяем браузер/i.test(t)}; }"
        )
    except Exception:  # noqa: BLE001 — страница перерисовывается/закрывается
        return
    key = id(page)
    text_len = int(state.get("len") or 0)
    if state.get("challenge"):
        # Челлендж идёт: пустотой не считаем, ждём его разрешения.
        empty_since.pop(key, None)
        started = challenge_since.setdefault(key, now)
        if now - started < CHALLENGE_STUCK_SECONDS:
            return
        count = reloads.get(key, 0)
        if count >= _MAX_RELOADS:
            return
        reloads[key] = count + 1
        challenge_since.pop(key, None)
        _log(
            f"челлендж WB завис на {CHALLENGE_STUCK_SECONDS:.0f} с "
            f"({url[:90]}) — перезапуск {count + 1}/{_MAX_RELOADS}"
        )
    elif text_len >= EMPTY_TEXT_LEN:
        challenge_since.pop(key, None)
        empty_since.pop(key, None)
        return
    else:
        # Пустая страница (не челлендж): считаем простой и перезагружаем.
        challenge_since.pop(key, None)
        started = empty_since.setdefault(key, now)
        if now - started < EMPTY_PAGE_AFTER_SECONDS:
            return
        count = reloads.get(key, 0)
        if count >= _MAX_RELOADS:
            return
        reloads[key] = count + 1
        empty_since.pop(key, None)
        _log(
            f"пустая страница WB ({url[:90]}) — авто-перезагрузка "
            f"{count + 1}/{_MAX_RELOADS}"
        )
    try:
        page.reload(wait_until="domcontentloaded", timeout=60_000)
    except Exception as exc:  # noqa: BLE001 — вкладку уже закрыли
        _log(f"не удалось перезагрузить страницу WB: {exc}")


def _session() -> int:
    from playwright.sync_api import sync_playwright

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    # sync_playwright живёт всё время, пока открыто окно (контекст держит
    # драйвер-процесс Chromium).
    with sync_playwright() as playwright:
        # Профиль может быть временно занят фоновым Crawl4AI (один Chromium
        # на user_data_dir) — даём обходу завершиться и пробуем ещё дважды.
        # Канал: сначала системный Edge (BROWSER_CHANNEL), при неудаче —
        # bundled Chromium (Edge может быть недоступен/повреждён).
        context = None
        last_error: Exception | None = None
        channels = [BROWSER_CHANNEL, None] if BROWSER_CHANNEL else [None]
        for attempt in range(1, 4):
            for channel in channels:
                try:
                    launch_kwargs = {
                        "headless": False,
                        "viewport": {"width": 1280, "height": 860},
                        "locale": "ru-RU",
                        # Анти-автоматизация: без флага --enable-automation у Chromium
                        # (по нему Wildberries/Ozon/DNS блокируют виджет выбора города
                        # и формы входа) и с отключённой blink-фичей AutomationControlled.
                        "ignore_default_args": ["--enable-automation"],
                        "args": ["--disable-blink-features=AutomationControlled"],
                    }
                    if channel:
                        launch_kwargs["channel"] = channel
                    context = playwright.chromium.launch_persistent_context(
                        str(PROFILE_DIR), **launch_kwargs
                    )
                    break
                except Exception as exc:  # noqa: BLE001 — профиль занят/браузер не ставился
                    last_error = exc
                    _log(
                        f"попытка {attempt} (канал {channel or 'chromium'}): "
                        f"Chromium не стартовал ({exc})"
                    )
            if context is not None:
                break
            if attempt < 3:
                time.sleep(5)
        if context is None:
            _log(f"окно браузера не открыто: {last_error}")
            return 1

        # Анти-автоматизация: navigator.webdriver → undefined на всех страницах
        # контекста — init-скрипт выполняется до скриптов страницы, поэтому
        # Wildberries/Ozon/DNS не видят флага автоматизации.
        try:
            context.add_init_script(WEBDRIVER_INIT_SCRIPT)
        except Exception as exc:  # noqa: BLE001 — не критично: окно всё равно откроется
            _log(f"webdriver init-скрипт не добавлен: {exc}")

        # Выборочная очистка протухших анти-бот cookies WB до открытия страниц.
        _clean_wb_antibot_cookies(context)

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
            # браузером живо, просто ждём (опрос раз в секунду) и попутно
            # следим за пустыми страницами WB (watchdog авто-перезагрузки).
            deadline = time.monotonic() + MAX_SESSION_SECONDS
            closed_by_user = False
            empty_since: dict[int, float] = {}  # id(page) → момент обнаружения пустоты
            challenge_since: dict[int, float] = {}  # id(page) → момент старта челленджа WBAAS
            reloads: dict[int, int] = {}  # id(page) → число авто-перезагрузок
            while True:
                try:
                    pages = list(context.pages)
                except Exception:
                    # Соединение с браузером разорвано / окно закрыто извне.
                    break
                if not pages:
                    closed_by_user = True
                    break
                now = time.monotonic()
                # Убираем записи закрытых вкладок (id объекта переиспользуется).
                alive = {id(page) for page in pages}
                for key in list(empty_since):
                    if key not in alive:
                        empty_since.pop(key, None)
                        challenge_since.pop(key, None)
                        reloads.pop(key, None)
                for page in pages:
                    _watchdog_page(page, empty_since, challenge_since, reloads, now)
                if now >= deadline:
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
