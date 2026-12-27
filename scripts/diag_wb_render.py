"""Диагностика: почему виджеты WB (город на wildberries.ru, форма входа на
wb.ru/id.wb.ru) висят в скелетоне в Playwright Chromium.

Сценарная матрица (каждый — свежий временный профиль, НЕ трогает
./crawl4ai_profile занятого сервера):

  plain-headed        — дефолтный запуск Playwright, без init-скриптов;
  prod-headed         — как open_browser_profile.py: ignore_default_args +
                        --disable-blink-features=AutomationControlled +
                        init-скрипт navigator.webdriver→undefined;
  prod-headed-noinit  — те же аргументы, БЕЗ init-скрипта (проверка, не
                        ломает ли сам init-скрипт загрузку чанков WB);
  prod-headless       — как фоновый crawl4ai (headless);
  edge-headed         — channel="msedge" (системный Edge: настоящий TLS/JA3,
                        системные сертификаты/кодеки);
  edge-headless       — то же headless.

Для каждой пары сценарий×URL логируются: console (все типы), pageerror,
requestfailed (текст ошибки сети), HTTP-ответы >=400 (403/429/CORS/CSP),
состояние DOM через поллинг (есть ли «Загружаем», рендерится ли input
телефона), navigator-флаги. Итог — JSON-отчёт diag_wb_report.json.

Запуск:
  .crawl4ai_venv\\Scripts\\python.exe scripts\\diag_wb_render.py [сценарии...]
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT = ROOT / "diag_wb_report.json"

# Консоль Windows не печатает кириллицу в cp866 — utf-8.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

URLS = ["https://wildberries.ru", "https://wb.ru"]
# Сколько секунд ждём догрузки виджета (поллинг DOM-состояния).
RENDER_WAIT_SECONDS = 25.0
# Таймаут одного goto (страница тяжёлая).
GOTO_TIMEOUT_MS = 60_000

# Продакшн-настройки open_browser_profile.py / crawl4ai_server.py.
PROD_ARGS = ["--disable-blink-features=AutomationControlled"]
PROD_IGNORE_DEFAULT_ARGS = ["--enable-automation"]
WEBDRIVER_INIT_SCRIPT = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"

SCENARIOS: dict[str, dict] = {
    "plain-headed": {"headless": False},
    "prod-headed": {
        "headless": False,
        "args": PROD_ARGS,
        "ignore_default_args": PROD_IGNORE_DEFAULT_ARGS,
        "init_script": WEBDRIVER_INIT_SCRIPT,
    },
    "prod-headed-noinit": {
        "headless": False,
        "args": PROD_ARGS,
        "ignore_default_args": PROD_IGNORE_DEFAULT_ARGS,
    },
    "prod-headless": {
        "headless": True,
        "args": PROD_ARGS,
        "ignore_default_args": PROD_IGNORE_DEFAULT_ARGS,
        "init_script": WEBDRIVER_INIT_SCRIPT,
    },
    "edge-headed": {
        "headless": False,
        "channel": "msedge",
        "args": PROD_ARGS,
        "ignore_default_args": PROD_IGNORE_DEFAULT_ARGS,
        "init_script": WEBDRIVER_INIT_SCRIPT,
    },
    "edge-headless": {
        "headless": True,
        "channel": "msedge",
        "args": PROD_ARGS,
        "ignore_default_args": PROD_IGNORE_DEFAULT_ARGS,
        "init_script": WEBDRIVER_INIT_SCRIPT,
    },
}

# DOM-зонд: состояние виджетов WB + сетевые ошибки из performance API.
DOM_PROBE_JS = r"""
() => {
  const body = document.body;
  const text = body ? body.innerText : "";
  const loading = /Загружаем/i.test(text);
  const inputs = Array.from(document.querySelectorAll("input")).map((i) => ({
    type: i.type || "",
    name: i.name || "",
    placeholder: (i.placeholder || "").slice(0, 80),
    visible: !!(i.offsetWidth || i.offsetHeight || i.getClientRects().length),
  })).slice(0, 30);
  const phone = inputs.find((i) =>
    i.type === "tel" || /телефон|phone|\+7/i.test(i.placeholder) || /phone|tel/i.test(i.name)
  );
  const res = performance.getEntriesByType("resource") || [];
  const badRes = res
    .filter((r) => r.responseStatus && r.responseStatus >= 400)
    .map((r) => ({ url: r.name.slice(0, 220), status: r.responseStatus }))
    .slice(0, 80);
  let wd = "n/a";
  try {
    const d = Object.getOwnPropertyDescriptor(Navigator.prototype, "webdriver");
    wd = d ? (d.get ? "getter-defined" : String(d.value)) : "absent";
  } catch (e) { wd = "err:" + e.message; }
  const headerButtons = Array.from(
    document.querySelectorAll("header button, header a, [class*='city' i]")
  )
    .map((e) => (e.textContent || "").trim().replace(/\s+/g, " "))
    .filter((t) => t && t.length <= 60)
    .slice(0, 25);
  return {
    url: location.href,
    title: document.title,
    textLen: text.length,
    loading,
    phone,
    scriptTags: document.querySelectorAll("script[src]").length,
    resCount: res.length,
    badRes,
    webdriver: wd,
    ua: navigator.userAgent,
    langs: (navigator.languages || []).join(","),
    headerButtons,
    textHead: text.slice(0, 400).replace(/\s+/g, " "),
  };
}
"""


def _truncate(text: str, limit: int = 300) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:limit]


class ScenarioRun:
    """Собирает все события одной страницы в списки для отчёта."""

    def __init__(self, scenario: str, url: str) -> None:
        self.scenario = scenario
        self.url = url
        self.console: list[dict] = []
        self.pageerror: list[dict] = []
        self.requestfailed: list[dict] = []
        self.bad_responses: list[dict] = []
        self.probes: list[dict] = []
        self.t0 = time.monotonic()

    def _elapsed(self) -> float:
        return round(time.monotonic() - self.t0, 1)

    def attach(self, page) -> None:
        def on_console(msg):
            # Пишем всё, что не «информационный шум»: errors/warnings первичны.
            if msg.type in ("error", "warning") or self._elapsed() < 15:
                self.console.append(
                    {
                        "t": self._elapsed(),
                        "type": msg.type,
                        "text": _truncate(msg.text, 400),
                        "loc": _truncate(str(msg.location), 160),
                    }
                )

        def on_pageerror(err):
            self.pageerror.append({"t": self._elapsed(), "text": _truncate(err, 600)})

        def on_requestfailed(request):
            self.requestfailed.append(
                {
                    "t": self._elapsed(),
                    "url": _truncate(request.url, 260),
                    "type": request.resource_type,
                    "failure": str(request.failure),
                }
            )

        def on_response(response):
            if response.status >= 400:
                self.bad_responses.append(
                    {
                        "t": self._elapsed(),
                        "url": _truncate(response.url, 260),
                        "status": response.status,
                        "type": response.request.resource_type,
                    }
                )

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("requestfailed", on_requestfailed)
        page.on("response", on_response)


async def run_one(browser_type, scenario_name: str, cfg: dict, url: str) -> dict:
    from playwright.async_api import async_playwright

    run = ScenarioRun(scenario_name, url)
    profile = tempfile.mkdtemp(prefix=f"wbdiag-{scenario_name}-")
    launch_kwargs: dict = {
        "headless": cfg["headless"],
        "viewport": {"width": 1280, "height": 860},
        "locale": "ru-RU",
    }
    if cfg.get("channel"):
        launch_kwargs["channel"] = cfg["channel"]
    if cfg.get("args"):
        launch_kwargs["args"] = list(cfg["args"])
    if cfg.get("ignore_default_args"):
        launch_kwargs["ignore_default_args"] = list(cfg["ignore_default_args"])

    async with async_playwright() as pw:
        chromium = getattr(pw, browser_type)
        try:
            context = await chromium.launch_persistent_context(profile, **launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            return {
                "scenario": scenario_name,
                "url": url,
                "error": f"launch failed: {exc}",
            }

        page = context.pages[0] if context.pages else await context.new_page()
        run.attach(page)
        if cfg.get("init_script"):
            await context.add_init_script(cfg["init_script"])

        goto_error = ""
        goto_status = None
        doc_body = ""
        doc_headers: dict[str, str] = {}
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
            if response is not None:
                goto_status = response.status
                # Тело/заголовки документного 403/429/498 — что пишет WAF WB.
                if goto_status in (403, 429, 498):
                    try:
                        doc_body = (await response.text())[:800]
                    except Exception:  # noqa: BLE001 — тело могло исчезнуть после редиректа
                        doc_body = ""
                    try:
                        doc_headers = {k: v for k, v in await response.all_headers()}
                    except Exception:  # noqa: BLE001
                        doc_headers = {}
        except Exception as exc:  # noqa: BLE001
            goto_error = _truncate(exc, 300)

        # Поллинг DOM-состояния: ждём либо виджет (город/телефон), либо таймаут.
        probe: dict = {}
        deadline = time.monotonic() + RENDER_WAIT_SECONDS
        while time.monotonic() < deadline:
            try:
                probe = await page.evaluate(DOM_PROBE_JS)
            except Exception as exc:  # noqa: BLE001 — идёт редирект/навигация:
                # не выходим, а ждём стабилизации страницы (цепочка редиректов).
                probe = {"probe_error": _truncate(exc, 200)}
            ready = (
                probe.get("phone")
                or (
                    probe.get("textLen", 0) > 3000
                    and not probe.get("loading")
                    and "wildberries" in str(probe.get("url", ""))
                )
            )
            if ready:
                break
            await asyncio.sleep(2.0)

        run.probes.append(probe)
        result = {
            "scenario": scenario_name,
            "url": url,
            "goto_error": goto_error,
            "goto_status": goto_status,
            "doc_body": doc_body,
            "doc_headers": doc_headers,
            "final_probe": probe,
            "console_errors": [c for c in run.console if c["type"] == "error"][:40],
            "console_warnings_count": sum(1 for c in run.console if c["type"] == "warning"),
            "console_all_first20": run.console[:20],
            "pageerror": run.pageerror[:20],
            "requestfailed": run.requestfailed[:40],
            "bad_responses": run.bad_responses[:60],
        }
        try:
            await context.close()
        except Exception:  # noqa: BLE001
            pass
    return result


def print_summary(res: dict) -> None:
    print("=" * 100)
    print(f"СЦЕНАРИЙ: {res['scenario']}  |  URL: {res['url']}")
    if res.get("error"):
        print(f"  ОШИБКА ЗАПУСКА: {res['error']}")
        return
    if res.get("goto_error"):
        print(f"  goto_error: {res['goto_error']}")
    if res.get("goto_status"):
        print(f"  goto HTTP status: {res['goto_status']}")
    if res.get("doc_body"):
        print(f"  doc body    : {_truncate(res['doc_body'], 400)!r}")
    if res.get("doc_headers"):
        interesting = {
            k: v
            for k, v in res["doc_headers"].items()
            if k.lower()
            in ("server", "via", "x-request-id", "wbaas", "content-type", "set-cookie", "x-wb-block", "retry-after")
        }
        print(f"  doc headers : {interesting}")
    probe = res.get("final_probe") or {}
    if probe.get("probe_error"):
        print(f"  probe_error: {probe['probe_error']}")
    print(f"  final_url : {probe.get('url')}")
    print(f"  title     : {probe.get('title')!r}")
    print(f"  textLen   : {probe.get('textLen')}  scriptTags: {probe.get('scriptTags')}  resources: {probe.get('resCount')}")
    print(f"  «Загружаем» висит: {probe.get('loading')}")
    print(f"  phone input: {probe.get('phone')}")
    print(f"  webdriver : {probe.get('webdriver')}  ua: {_truncate(probe.get('ua', ''), 120)}")
    print(f"  langs     : {probe.get('langs')}")
    if probe.get("headerButtons"):
        print(f"  header    : {probe.get('headerButtons')[:12]}")
    if probe.get("textHead"):
        print(f"  textHead  : {probe.get('textHead')[:200]!r}")
    bad = res.get("bad_responses") or []
    print(f"  HTTP>=400 ({len(bad)}):")
    for item in bad[:15]:
        print(f"    [{item['status']}] {item['type']}: {item['url']}")
    failed = res.get("requestfailed") or []
    print(f"  requestfailed ({len(failed)}):")
    for item in failed[:15]:
        print(f"    {item['type']}: {item['failure']} — {item['url']}")
    errs = res.get("pageerror") or []
    print(f"  pageerror ({len(errs)}):")
    for item in errs[:8]:
        print(f"    {item['text'][:200]}")
    cerrs = res.get("console_errors") or []
    print(f"  console errors ({len(cerrs)}):")
    for item in cerrs[:10]:
        print(f"    {item['text'][:200]} @ {item['loc']}")


async def main() -> int:
    from playwright.async_api import async_playwright

    # Предпроверка: какие браузеры реально доступны.
    async with async_playwright() as pw:
        pass

    wanted = sys.argv[1:] or list(SCENARIOS.keys())
    results: list[dict] = []
    for scenario_name in wanted:
        cfg = SCENARIOS.get(scenario_name)
        if cfg is None:
            print(f"[diag] неизвестный сценарий: {scenario_name}", file=sys.stderr)
            continue
        for url in URLS:
            print(f"\n[diag] ▶ {scenario_name} → {url} ...", flush=True)
            try:
                res = await asyncio.wait_for(
                    run_one("chromium", scenario_name, cfg, url), timeout=180
                )
            except Exception as exc:  # noqa: BLE001 — сценарий не должен ронять остальные
                res = {"scenario": scenario_name, "url": url, "error": _truncate(exc, 300)}
            print_summary(res)
            results.append(res)

    REPORT.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n[diag] отчёт: {REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
