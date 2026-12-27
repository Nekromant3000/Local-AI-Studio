"""Приёмочная проверка фикса виджетов Wildberries (headed + Edge + watchdog).

Проверяются ОБА требования задачи продакшн-конфигурацией open_browser_profile.py
(канал msedge с фоллбэком на bundled Chromium, ignore_default_args,
--disable-blink-features=AutomationControlled, locale=ru-RU, init-скрипт
navigator.webdriver→undefined, очистка протухших WBAAS cookies):

  Test 1  https://wildberries.ru — виджет города НЕ висит на «Загружаем»:
          body отрендерен (textLen > 2500), в шапке есть кнопка города
          («Москва»/выбранный город), title настоящий.
  Test 2  https://id.wb.ru — форма входа отрендерилась: текст «Войдите с
          WB ID»/«Получить код»/«+7» и хотя бы один input виден.

Оба теста устойчивы к known-флейкам, которые чинит продакшн-скрипт:
  * HTTP 498 — штатные первые ворота WBAAS (headed решает челлендж сам);
  * челлендж WBAAS «Проверяем браузер» — proof-of-work на десятки секунд
    (замер: ~40 с, scripts/probe_wb_challenge_timing.py): НЕ перезагружаем,
    ждём его разрешения (как watchdog open_browser_profile.py);
  * пустая страница (HTTP 429 на чанках id.wb.ru — текст 0) — авто-
    перезагрузка через EMPTY_AFTER секунд (до MAX_RELOADS раз): после
    reload чанки берутся из HTTP-кэша.

Запуск:
  .crawl4ai_venv\\Scripts\\python.exe scripts\\verify_wb_fix.py
  .crawl4ai_venv\\Scripts\\python.exe scripts\\verify_wb_fix.py --profile crawl4ai_profile

Код возврата: 0 — оба теста PASS, 1 — есть FAIL.
"""

from __future__ import annotations

import argparse
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Продакшн-конфигурация и утилиты — из самого open_browser_profile.py (единый
# источник: чистим cookies тем же кодом, что и видимое окно).
from open_browser_profile import (  # noqa: E402
    BROWSER_CHANNEL,
    WEBDRIVER_INIT_SCRIPT,
    _clean_wb_antibot_cookies,
)

# Консоль Windows не печатает кириллицу в cp866 — utf-8.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# Продакшн-параметры запуска (см. open_browser_profile._session).
LAUNCH_KWARGS: dict = {
    "headless": False,
    "viewport": {"width": 1280, "height": 860},
    "locale": "ru-RU",
    "ignore_default_args": ["--enable-automation"],
    "args": ["--disable-blink-features=AutomationControlled"],
}

URL_MAIN = "https://wildberries.ru"
URL_ID = "https://id.wb.ru"

# Пороги «пустой страницы» для авто-перезагрузки (как watchdog продакшна).
EMPTY_TEXT_LEN = 30  # порог пустоты: текст короче — страница не отрендерена
EMPTY_AFTER_SECONDS = 8.0
MAX_RELOADS = 3
# Челлендж WBAAS (PoW) живёт десятки секунд — не перезагружаем, ждём; если
# висит дольше — один перезапуск (как CHALLENGE_STUCK_SECONDS в продакшне).
CHALLENGE_STUCK_SECONDS = 90.0

# Test 1: виджет города на wildberries.ru.
MAIN_PROBE_JS = r"""
() => {
  const text = (document.body && document.body.innerText) || "";
  const loading = /Загружаем/i.test(text);
  const challenge = /Проверяем браузер/i.test(text);
  const cityEls = Array.from(
    document.querySelectorAll("[class*='city' i], [data-testid*='city' i]")
  )
    .map((e) => (e.textContent || "").trim().replace(/\s+/g, " "))
    .filter((t) => t && t.length <= 60)
    .slice(0, 10);
  return {
    url: location.href,
    title: document.title,
    textLen: text.length,
    loading,
    challenge,
    cityEls,
    textHead: text.slice(0, 200).replace(/\s+/g, " "),
  };
}
"""

# Test 2: форма входа на id.wb.ru (телефон + кнопка «Получить код»).
ID_PROBE_JS = r"""
() => {
  const text = (document.body && document.body.innerText) || "";
  const challenge = /Проверяем браузер/i.test(text);
  const inputs = Array.from(document.querySelectorAll("input")).map((i) => ({
    type: i.type || "",
    name: i.name || "",
    placeholder: (i.placeholder || "").slice(0, 80),
    visible: !!(i.offsetWidth || i.offsetHeight || i.getClientRects().length),
  }));
  return {
    url: location.href,
    title: document.title,
    textLen: text.length,
    challenge,
    form: /Войдите с WB ID|Получить код|\+7/.test(text),
    inputs,
    textHead: text.slice(0, 300).replace(/\s+/g, " "),
  };
}
"""


def _truncate(text: object, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _probe(page, js: str) -> dict:
    """DOM-зонд: во время редиректов/навигации evaluate может упасть —
    не выходим, возвращаем marker с ошибкой (поллинг продолжится)."""
    try:
        return page.evaluate(js)
    except Exception as exc:  # noqa: BLE001
        return {"probe_error": _truncate(exc, 150)}


def _wait_ready(
    page,
    js: str,
    ready_fn,
    label: str,
    poll_seconds: float = 2.0,
    timeout_seconds: float = 45.0,
) -> tuple[bool, dict, int]:
    """Поллинг готовности страницы + логика watchdog open_browser_profile.py:
    * пустая страница (не челлендж) EMPTY_AFTER_SECONDS — reload (до
      MAX_RELOADS раз; чанки после reload из HTTP-кэша);
    * челлендж «Проверяем браузер» (PoW) — НЕ перезагружаем, он разрешается
      сам за десятки секунд; reload сорвал бы вычисление. Висит дольше
      CHALLENGE_STUCK_SECONDS — один перезапуск.

    Возвращает (ready, последний_зонд, число_перезагрузок)."""
    reloads = 0
    empty_since: float | None = None
    challenge_since: float | None = None
    deadline = time.monotonic() + timeout_seconds
    probe: dict = {}
    while time.monotonic() < deadline:
        probe = _probe(page, js)
        if probe.get("probe_error"):
            empty_since = None
            time.sleep(poll_seconds)
            continue
        text_len = int(probe.get("textLen") or 0)
        if ready_fn(probe) and text_len >= EMPTY_TEXT_LEN:
            print(f"  [{label}] готово: textLen={text_len} "
                  f"перезагрузок={reloads}")
            return True, probe, reloads
        now = time.monotonic()
        if probe.get("challenge"):
            # Челлендж WBAAS идёт: не пустота, ждём его разрешения.
            empty_since = None
            if challenge_since is None:
                challenge_since = now
                print(f"  [{label}] челлендж WBAAS (PoW) — ждём разрешения "
                      f"(до {CHALLENGE_STUCK_SECONDS:.0f} с)")
            elif now - challenge_since >= CHALLENGE_STUCK_SECONDS:
                if reloads >= MAX_RELOADS:
                    print(f"  [{label}] челлендж завис, лимит перезагрузок "
                          f"({MAX_RELOADS}) исчерпан")
                    return False, probe, reloads
                reloads += 1
                challenge_since = None
                print(f"  [{label}] челлендж завис — перезапуск "
                      f"{reloads}/{MAX_RELOADS}")
                try:
                    page.reload(wait_until="domcontentloaded", timeout=60_000)
                except Exception as exc:  # noqa: BLE001
                    print(f"  [{label}] reload не удался: "
                          f"{_truncate(exc, 120)}")
        elif text_len < EMPTY_TEXT_LEN:
            # Пустая страница (429 на чанках) — считаем простой и
            # перезагружаем (чанки после reload из HTTP-кэша).
            challenge_since = None
            if empty_since is None:
                empty_since = now
                print(f"  [{label}] пустая страница (textLen={text_len}, "
                      f"{_truncate(probe.get('textHead'), 60)!r}) — ждём "
                      f"{EMPTY_AFTER_SECONDS:.0f} с до перезагрузки")
            elif now - empty_since >= EMPTY_AFTER_SECONDS:
                if reloads >= MAX_RELOADS:
                    print(f"  [{label}] пустая страница, лимит перезагрузок "
                          f"({MAX_RELOADS}) исчерпан")
                    return False, probe, reloads
                reloads += 1
                empty_since = None
                print(f"  [{label}] авто-перезагрузка {reloads}/{MAX_RELOADS}")
                try:
                    page.reload(wait_until="domcontentloaded", timeout=60_000)
                except Exception as exc:  # noqa: BLE001
                    print(f"  [{label}] reload не удался: "
                          f"{_truncate(exc, 120)}")
        else:
            # Текст есть, но готовости нет — виджет ещё догружается.
            empty_since = None
            challenge_since = None
        time.sleep(poll_seconds)
    return False, probe, reloads


def test_main_city(page) -> tuple[bool, dict]:
    """Test 1: wildberries.ru — город загружен, «Загружаем» не висит."""
    print(f"\n=== Test 1: {URL_MAIN} — виджет города ===")
    try:
        page.goto(URL_MAIN, wait_until="domcontentloaded", timeout=60_000)
    except Exception as exc:  # noqa: BLE001 — 498-редиректы/таймауты WBAAS
        print(f"  goto: {_truncate(exc, 150)} (продолжаем — челлендж WBAAS)")

    def ready(p: dict) -> bool:
        return (
            not p.get("loading")
            and int(p.get("textLen") or 0) > 2500
            and bool(p.get("cityEls"))
            and "wildberries" in str(p.get("url", ""))
        )

    # Таймаут с запасом: челлендж WBAAS (PoW) решает ~40 с + рендер витрины.
    ok, probe, reloads = _wait_ready(
        page, MAIN_PROBE_JS, ready, "test1", timeout_seconds=100.0
    )
    print(f"  final_url : {probe.get('url')}")
    print(f"  title     : {_truncate(probe.get('title'), 90)!r}")
    print(f"  textLen   : {probe.get('textLen')}  «Загружаем»: "
          f"{probe.get('loading')}")
    print(f"  город     : {probe.get('cityEls')}")
    print(f"  textHead  : {_truncate(probe.get('textHead'), 150)!r}")
    print(f"  ИТОГ: {'PASS — город загружен' if ok else 'FAIL — виджет города не загрузился'}")
    return ok, probe


def test_id_login(page) -> tuple[bool, dict]:
    """Test 2: id.wb.ru — форма входа (телефон «+7»/«Получить код») отрендерена."""
    print(f"\n=== Test 2: {URL_ID} — форма входа ===")
    try:
        page.goto(URL_ID, wait_until="domcontentloaded", timeout=60_000)
    except Exception as exc:  # noqa: BLE001
        print(f"  goto: {_truncate(exc, 150)} (продолжаем)")

    def ready(p: dict) -> bool:
        visible_inputs = [i for i in (p.get("inputs") or []) if i.get("visible")]
        return bool(p.get("form")) and bool(visible_inputs)

    ok, probe, reloads = _wait_ready(
        page, ID_PROBE_JS, ready, "test2", timeout_seconds=60.0
    )
    print(f"  final_url : {probe.get('url')}")
    print(f"  title     : {_truncate(probe.get('title'), 90)!r}")
    print(f"  textLen   : {probe.get('textLen')}  форма: {probe.get('form')}")
    print(f"  inputs    : {probe.get('inputs')}")
    print(f"  textHead  : {_truncate(probe.get('textHead'), 200)!r}")
    print(f"  ИТОГ: {'PASS — форма входа отрендерена' if ok else 'FAIL — форма входа не отрендерилась'}")
    return ok, probe


def main() -> int:
    parser = argparse.ArgumentParser(description="Приёмочная проверка WB-фикса")
    parser.add_argument(
        "--profile",
        default=None,
        help="путь к профилю Chromium (по умолчанию — свежий временный; "
             "crawl4ai_profile — реальный профиль продакшна)",
    )
    args = parser.parse_args()

    profile = args.profile or tempfile.mkdtemp(prefix="wbverify-")
    print(f"профиль: {profile}")
    print(f"канал  : {BROWSER_CHANNEL or 'bundled Chromium'}")

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        # Как в продакшне: сначала системный Edge, при неудаче — bundled.
        context = None
        channels = [BROWSER_CHANNEL, None] if BROWSER_CHANNEL else [None]
        last_error: Exception | None = None
        for channel in channels:
            try:
                kwargs = dict(LAUNCH_KWARGS)
                if channel:
                    kwargs["channel"] = channel
                context = pw.chromium.launch_persistent_context(
                    profile, **kwargs
                )
                print(f"браузер : {channel or 'bundled Chromium'}")
                break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                print(f"канал {channel or 'chromium'} не стартовал: "
                      f"{_truncate(exc, 150)}")
        if context is None:
            print(f"FAIL — браузер не запущен: {last_error}")
            return 1

        try:
            context.add_init_script(WEBDRIVER_INIT_SCRIPT)
            _clean_wb_antibot_cookies(context)

            page = context.pages[0] if context.pages else context.new_page()
            ok1, _ = test_main_city(page)
            page2 = context.new_page()
            ok2, _ = test_id_login(page2)
        finally:
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass

    print("\n" + "=" * 60)
    print(f"Test 1 wildberries.ru (город)   : {'PASS' if ok1 else 'FAIL'}")
    print(f"Test 2 id.wb.ru (форма входа)   : {'PASS' if ok2 else 'FAIL'}")
    return 0 if (ok1 and ok2) else 1


if __name__ == "__main__":
    raise SystemExit(main())
