"""System, settings and token endpoints."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .. import compaction_service, gas_store
from ..attachments import get_attachment_bytes, is_docx_attachment, is_text_attachment
from ..config import (
    CHAT_DIR,
    DATA_DIR,
    PROJECT_ROOT,
    ChatDirError,
    DEFAULT_HARNESS_CUSTOM_CMD,
    DEFAULT_HARNESS_PRESET,
    HARNESS_PRESETS,
    SEARCH_MODES,
    SEARCH_PROVIDERS,
    DEFAULT_SHOP_CITY,
    DEFAULT_SHOP_MODE,
    DEFAULT_SHOP_SCOPE,
    SHOP_MODES,
    SHOP_SCOPES,
    normalize_thinking_level,
    public_settings,
    load_settings,
    save_settings,
    set_chat_dir,
)
from .auth import auth_state
from ..docx import docx_bytes_to_markdown
from ..llm import (
    LLMError,
    MAX_TEXT_ATTACHMENT_CHARS,
    is_non_chat_model,
    list_models,
    model_thinking_profile,
    normalize_base_url,
    normalize_verbosity,
)
from ..python_executor import (
    WorkspaceError,
    _workspace_meta_file,
    clear_workspace_meta,
    restore_workspace_backup,
    save_workspace_meta,
    workspace_dir_for,
    workspace_info,
)
from ..system_presets import (
    delete_preset,
    import_presets_from_chats,
    load_presets,
    save_preset,
)
from ..tokens import (
    FILE_TOKEN_ESTIMATE,
    FRAME_TOKEN_ESTIMATE,
    count_request,
    count_tokens,
    plan_chat_context,
)
from ..url_context import gather_url_context
from ..youtube_service import gather_video_frames, gather_youtube_context
from ..utils import (
    InvalidNameError,
    atomic_write_json,
    chat_id_decode,
    utc_now_iso,
)

router = APIRouter(prefix="/api", tags=["system"])


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    baseUrl: str | None = None
    apiKey: str | None = None
    clearApiKey: bool = False
    braveApiKey: str | None = None
    clearBraveApiKey: bool = False
    tavilyApiKey: str | None = None
    clearTavilyApiKey: bool = False
    model: str | None = None
    reasoningMode: bool | None = None
    thinkingLevel: str | None = None
    temperature: float | None = None
    maxOutputTokens: int | None = None
    topP: float | None = None
    sendAttachments: bool | None = None
    contextWindow: int | None = None
    urlContext: bool | None = None
    searchEnabled: bool | None = None
    searchMode: str | None = None
    responseVerbosity: str | None = None
    cleanRussian: bool | None = None
    diagnosticMode: bool | None = None
    searchProvider: str | None = None
    searxngUrl: str | None = None
    braveApiKey: str | None = None
    tavilyApiKey: str | None = None
    # «Вайб-шопинг» (Этап 1): режим, фильтр площадок, город/ПВЗ.
    vibeShoppingMode: str | None = None
    shopScope: str | None = None
    shopCity: str | None = None


class SystemPresetBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str | None = None
    title: str = ""
    text: str = ""


class TokenCountRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    texts: list[str] = Field(default_factory=list)
    system: str = ""
    imageCount: int = 0
    fileCount: int = 0
    thoughtTexts: list[str] = Field(default_factory=list)
    chatId: str | None = None
    urlContext: bool = True


@router.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "time": utc_now_iso(),
        "chatDir": str(CHAT_DIR),
        "chatDirExists": CHAT_DIR.is_dir(),
    }


@router.get("/settings")
def get_settings() -> dict[str, Any]:
    return {
        "settings": public_settings(load_settings()),
        "chatDir": str(CHAT_DIR),
    }


@router.put("/settings")
def update_settings(payload: SettingsUpdate) -> dict[str, Any]:
    current = load_settings()
    changed = payload.model_dump(exclude_unset=True)

    base_url = changed.get("baseUrl")
    if base_url is not None:
        parsed = urlparse(base_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise HTTPException(400, "Base URL должен начинаться с http:// или https://")
        current["baseUrl"] = base_url.strip()

    if "apiKey" in changed and changed["apiKey"] is not None:
        key = str(changed["apiKey"]).strip()
        if key:
            current["apiKey"] = key
    if payload.clearApiKey:
        current["apiKey"] = ""

    # Проверяем provider/mode заранее — load_settings тихо вернёт дефолт при мусоре.
    provider = str(changed.get("searchProvider") or "").strip().lower()
    if changed.get("searchProvider") is not None and provider and provider not in SEARCH_PROVIDERS:
        raise HTTPException(400, "Поисковый провайдер: searxng_crawl | ddgs | searxng | brave | tavily")
    mode = str(changed.get("searchMode") or "").strip().lower()
    if changed.get("searchMode") is not None and mode and mode not in SEARCH_MODES:
        raise HTTPException(400, "Режим поиска: auto | always | deep")
    # «Вайб-шопинг»: режим и фильтр площадок проверяем заранее (load_settings
    # тихо вернёт дефолт при мусоре).
    shop_mode = str(changed.get("vibeShoppingMode") or "").strip().lower()
    if changed.get("vibeShoppingMode") is not None and shop_mode and shop_mode not in SHOP_MODES:
        raise HTTPException(400, "Режим вайб-шопинга: off | auto | on")
    shop_scope = str(changed.get("shopScope") or "").strip().lower()
    if changed.get("shopScope") is not None and shop_scope and shop_scope not in SHOP_SCOPES:
        raise HTTPException(400, "Фильтр площадок: retail | marketplaces | all")
    searxng = str(changed.get("searxngUrl") or "").strip()
    if changed.get("searxngUrl") is not None and searxng:
        if "://" not in searxng and not searxng.startswith("localhost"):
            searxng = "http://" + searxng
        parsed_searx = urlparse(searxng)
        if parsed_searx.scheme not in ("http", "https") or not parsed_searx.netloc:
            raise HTTPException(400, "searxngUrl должен быть вида http://localhost:8888")
        changed["searxngUrl"] = searxng.rstrip("/")

    # Ключи веб-поиска: непустая строка — сохранить, clear*-флаг — стереть.
    for key, clear_flag in (
        ("braveApiKey", payload.clearBraveApiKey),
        ("tavilyApiKey", payload.clearTavilyApiKey),
    ):
        if changed.get(key) is not None and str(changed[key]).strip():
            current[key] = str(changed[key]).strip()
        if clear_flag:
            current[key] = ""

    for key in ("model", "reasoningMode", "thinkingLevel", "temperature", "maxOutputTokens", "topP", "sendAttachments", "contextWindow", "urlContext", "searchEnabled", "searchMode", "responseVerbosity", "cleanRussian", "diagnosticMode", "searchProvider", "searxngUrl", "vibeShoppingMode", "shopScope", "shopCity"):
        if key in changed and changed[key] is not None:
            current[key] = changed[key]

    current["cleanRussian"] = bool(current.get("cleanRussian", True))
    current["diagnosticMode"] = bool(current.get("diagnosticMode", False))
    # «Вайб-шопинг»: нормализация после копирования (город — непустая строка).
    current["vibeShoppingMode"] = (
        str(current.get("vibeShoppingMode") or "").strip().lower()
        if str(current.get("vibeShoppingMode") or "").strip().lower() in SHOP_MODES
        else DEFAULT_SHOP_MODE
    )
    current["shopScope"] = (
        str(current.get("shopScope") or "").strip().lower()
        if str(current.get("shopScope") or "").strip().lower() in SHOP_SCOPES
        else DEFAULT_SHOP_SCOPE
    )
    current["shopCity"] = str(current.get("shopCity") or "").strip() or DEFAULT_SHOP_CITY
    current["thinkingLevel"] = normalize_thinking_level(current.get("thinkingLevel"))
    current["responseVerbosity"] = normalize_verbosity(current.get("responseVerbosity"))
    current["reasoningMode"] = current["thinkingLevel"] != "NONE"

    current["temperature"] = min(2.0, max(0.0, float(current.get("temperature", 1.0))))
    current["topP"] = min(1.0, max(0.0, float(current.get("topP", 0.95))))
    current["maxOutputTokens"] = min(262144, max(1, int(current.get("maxOutputTokens", 8192))))
    current["contextWindow"] = min(2_000_000, max(2048, int(current.get("contextWindow", 131072))))

    saved = save_settings(current)
    return {"settings": public_settings(saved), "chatDir": str(CHAT_DIR)}


# ─── Вайб-шопинг: видимое окно браузера с постоянным профилем ───────────────
# POST /api/search/open-browser-profile запускает open_browser_profile.py
# (корень проекта) через .crawl4ai_venv\Scripts\pythonw.exe — видимое окно
# Chromium с тем же постоянным профилем ./crawl4ai_profile, что и фоновый
# Crawl4AI. На стартовой локальной странице (browser_start.html) — крупные
# кнопки быстрого перехода в DNS / Ситилинк / М.Видео / Ozon / Wildberries /
# Яндекс Маркет: пользователь вручную проходит капчу, выбирает город/ПВЗ и
# входит в аккаунты, а cookies остаются для фоновых обходов. Окно живёт до
# закрытия пользователем крестиком (безопасный верхний предел — 15 минут).
# Отказа «окно уже открыто» нет: если предыдущий экземпляр ещё числится
# запущенным (или висит без окна после закрытия крестиком), аккуратно
# завершаем его дерево (taskkill /F /T /PID: pythonw → node-драйвер →
# Chromium), ждём освобождения профиля и сразу запускаем новое окно.


_browser_profile_proc: subprocess.Popen[bytes] | None = None
# Сериализация запусков: два одновременных POST не должны поднять два
# Chromium с одним профилем ./crawl4ai_profile.
_browser_profile_lock = asyncio.Lock()


def _pid_running(pid: int) -> bool:
    """Жив ли процесс с таким PID: tasklist /FI "PID eq N" /FO CSV /NH.
    Аналог _tasklist_running, но по PID (русскоязычный Windows при пустом
    результате печатает «INFO: Нет задач…» — разбираем только CSV-строки,
    начинающиеся с кавычки)."""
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
        match = re.match(r'^"[^"]*","(\d+)"', line.strip())
        if match and int(match.group(1)) == pid:
            return True
    return False


def _terminate_browser_profile_tree(pid: int, timeout_s: float = 10.0) -> bool:
    """Аккуратно завершает ПРЕДЫДУЩИЙ экземпляр open_browser_profile.py
    (блокирующая): taskkill /F /T /PID убивает всё дерево (pythonw →
    node-драйвер → Chromium), затем ждём исчезновения процесса из системы —
    иначе новое окно не возьмёт профиль ./crawl4ai_profile. True — процесс
    исчез."""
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
    deadline = time.monotonic() + timeout_s
    while _pid_running(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


@router.post("/search/open-browser-profile")
async def open_browser_profile() -> dict[str, Any]:
    """Открывает видимое окно Chromium с профилем ./crawl4ai_profile.

    На стартовой странице (browser_start.html в корне проекта) — крупные
    кнопки быстрого перехода в DNS / Ситилинк / М.Видео / Ozon / Wildberries /
    Яндекс Маркет. Окно живёт до тех пор, пока пользователь не закроет его
    крестиком (безопасный верхний предел — 15 минут); ошибки запуска
    пишутся в ``open_browser_profile.log`` в корне проекта (pythonw — без
    консоли).

    Предыдущий экземпляр, если он ещё числится запущенным (или висит без
    окна после закрытия крестиком), не становится причиной отказа «окно уже
    открыто»: его дерево аккуратно завершается и сразу запускается новое
    окно. ``replaced: true`` в ответе — предыдущий процесс был завершён."""
    global _browser_profile_proc
    async with _browser_profile_lock:
        venv_dir = PROJECT_ROOT / ".crawl4ai_venv" / "Scripts"
        launcher = venv_dir / "pythonw.exe"
        if not launcher.is_file():
            launcher = venv_dir / "python.exe"
        script = PROJECT_ROOT / "open_browser_profile.py"
        if not launcher.is_file() or not script.is_file():
            raise HTTPException(
                500,
                "Браузерный профиль недоступен: нет .crawl4ai_venv\\Scripts\\pythonw.exe "
                "или open_browser_profile.py в корне проекта",
            )

        replaced = False
        proc = _browser_profile_proc
        if proc is not None and proc.poll() is None:
            # Старый экземпляр ещё числится запущенным (или висит без окна):
            # аккуратно завершаем его дерево и ждём освобождения профиля —
            # вместо отказа «окно уже открыто» сразу открываем новое окно.
            await run_in_threadpool(_terminate_browser_profile_tree, proc.pid)
            replaced = True
            _browser_profile_proc = None

        def _spawn() -> subprocess.Popen[bytes]:
            # Лог отдельным файлом: pythonw не имеет консоли, stderr не перехватить.
            log_file = open(PROJECT_ROOT / "open_browser_profile.log", "ab")
            try:
                return subprocess.Popen(
                    [str(launcher), str(script)],
                    cwd=str(PROJECT_ROOT),
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            finally:
                log_file.close()

        proc = await run_in_threadpool(_spawn)
        _browser_profile_proc = proc
    return {"ok": True, "pid": proc.pid, "replaced": replaced}


# ─── Браузерное расширение: захват страницы активной вкладки ────────────────
# Задел под расширение-клиент (chrome-extension://…): POST приходит из
# фонового скрипта расширения с данными активной вкладки и кладётся в
# короткоживущий буфер в памяти сервера — последующие шаги подставят его
# в контекст чата. CORS для origin расширений настроен в main.py.


class ExtensionIngestPageBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    url: str = ""
    title: str = ""
    text: str = ""
    html_snippet: str = ""


# Последние принятые страницы (в памяти процесса; для чата — «контекст
# активной вкладки»). Ограничиваем размер, чтобы не копить мусор.
_EXTENSION_PAGE_LIMIT = 20
MAX_EXTENSION_TEXT_CHARS = 200_000
MAX_EXTENSION_HTML_CHARS = 100_000
_extension_pages: list[dict[str, Any]] = []


@router.post("/extension/ingest-page")
def extension_ingest_page(payload: ExtensionIngestPageBody) -> dict[str, Any]:
    """Принимает страницу активной вкладки браузера из расширения:
    ``{url, title, text, html_snippet}``. Нормализует, обрезает по лимитам
    и кладёт в буфер (список ``_extension_pages``); возвращает принятое
    представление страницы и его хэш-идентификатор."""
    url = str(payload.url or "").strip()
    if not url:
        raise HTTPException(400, "url страницы обязателен")
    page = {
        "url": url[:2000],
        "title": str(payload.title or "").strip()[:500],
        "text": str(payload.text or "").strip()[:MAX_EXTENSION_TEXT_CHARS],
        "html_snippet": str(payload.html_snippet or "").strip()[:MAX_EXTENSION_HTML_CHARS],
        "receivedAt": utc_now_iso(),
    }
    _extension_pages.append(page)
    del _extension_pages[:-_EXTENSION_PAGE_LIMIT]
    return {"ok": True, "page": page, "buffered": len(_extension_pages)}


# ─── CLI-агент (Харнес): настройки строго для локального ПК / доверенных ────


class HarnessSettingsBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    harnessPreset: str | None = None
    harnessCustomCmd: str | None = None
    harnessShowTerminal: bool | None = None


def _require_trusted(request: Request) -> None:
    """Настройки CLI-агента видит и меняет ТОЛЬКО локальный ПК или доверенное
    устройство (is_local or is_trusted); гость получает 403 TRUSTED_ONLY."""
    state = auth_state(request)
    if not (state["isLocal"] or state["isTrusted"]):
        raise HTTPException(403, "TRUSTED_ONLY")


def _harness_snapshot(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "harnessPreset": str(settings.get("harnessPreset") or DEFAULT_HARNESS_PRESET),
        "harnessCustomCmd": str(
            settings.get("harnessCustomCmd") or DEFAULT_HARNESS_CUSTOM_CMD
        ),
        "harnessShowTerminal": bool(settings.get("harnessShowTerminal", False)),
    }


@router.get("/settings/harness")
def get_harness_settings(request: Request) -> dict[str, Any]:
    """Настройки CLI-агента (Харнес). Только локальный ПК / доверенное
    устройство: в общий GET /api/settings эти ключи намеренно не входят."""
    _require_trusted(request)
    return _harness_snapshot(load_settings())


@router.post("/settings/harness")
def update_harness_settings(
    payload: HarnessSettingsBody, request: Request
) -> dict[str, Any]:
    """Сохраняет harnessPreset / harnessCustomCmd / harnessShowTerminal.
    Только локальный ПК или доверенное устройство."""
    _require_trusted(request)
    current = load_settings()
    changed = payload.model_dump(exclude_unset=True)

    if changed.get("harnessPreset") is not None:
        preset = str(changed["harnessPreset"]).strip().lower()
        if preset not in HARNESS_PRESETS:
            raise HTTPException(400, "Пресет CLI-агента: opencode | claude | gemini | custom")
        current["harnessPreset"] = preset

    if changed.get("harnessCustomCmd") is not None:
        custom = str(changed["harnessCustomCmd"]).strip()
        if not custom:
            raise HTTPException(400, "Кастомная команда не может быть пустой")
        current["harnessCustomCmd"] = custom

    if changed.get("harnessShowTerminal") is not None:
        current["harnessShowTerminal"] = bool(changed["harnessShowTerminal"])

    saved = save_settings(current)
    return _harness_snapshot(saved)


# ─── Удалённое управление процессами локального движка (старт/стоп) ─────────
# Пресеты движков живут на фронтенде (localStorage); бэкенд stateless:
# startCommand / stopCommand / processName / baseUrl приходят в теле запроса.
# Оба эндпоинта защищены PIN-сессией: запустить или остановить процессы может
# только аутентифицированный клиент (локальный ПК всегда; внешний — только с
# валидным PIN: заголовок X-Access-Pin или cookie las_session).


class EngineStartBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    baseUrl: str = ""
    startCommand: str = ""
    # Необязательная команда мягкой остановки ПРЕДЫДУЩЕГО движка (выполняется
    # перед запуском нового; например, для LM Studio — lms unload --all).
    stopCommand: str = ""
    processName: str = ""
    # Подсказка типа движка с фронтенда ("lmstudio" | "basalt" | "strata"):
    # для LM Studio включаем расширенный stop (lms unload/server stop +
    # taskkill всех процессов семейства); если пуста — определяем по
    # baseUrl/processName.
    engine: str = ""


class EngineStopBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    # Мягкая остановка (CLI движка): выполняется ПЕРЕД принудительным
    # taskkill; если пуста или процесс всё ещё висит — добиваем processName.
    stopCommand: str = ""
    processName: str = ""
    # Подсказка типа движка ("lmstudio" | "basalt" | "strata") + baseUrl
    # пресета: для семейства LM Studio/Bionic — расширенный stop (см.
    # _lmstudio_full_stop).
    baseUrl: str = ""
    engine: str = ""


def _require_engine_auth(request: Request) -> None:
    """Управление процессами движка (старт/стоп) — только для
    аутентифицированного клиента: локальный ПК аутентифицирован всегда,
    внешний — только с валидным PIN (заголовок/cookie). Гость без входа
    по PIN получает 401 PIN_REQUIRED."""
    if not auth_state(request)["authenticated"]:
        raise HTTPException(401, "PIN_REQUIRED")


_PROCESS_NAME_RE = re.compile(r"^[A-Za-z0-9_.\- ]+$")


def _sanitize_process_name(value: str) -> str:
    """processName для taskkill/tasklist: только безопасные символы
    (пробелы разрешены — имена вида «LM Studio.exe»). Пустая строка —
    поле не задано (у пресета могут быть только label/baseUrl)."""
    name = str(value or "").strip()
    if not name:
        return ""
    if not _PROCESS_NAME_RE.match(name):
        raise HTTPException(
            400,
            "Некорректное имя процесса (processName): допустимы буквы, "
            "цифры, точка, дефис, подчёркивание и пробелы",
        )
    return name


def _tasklist_running(process_name: str) -> bool:
    """Запущен ли процесс: tasklist /FO CSV. Русскоязычный Windows при
    пустом результате печатает «INFO: Нет задач…» вместо пустого списка —
    поэтому разбираем только CSV-строки, начинающиеся с кавычки, и
    сравниваем первое поле без учёта регистра (локаль не важна)."""
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {process_name}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    target = process_name.strip().lower()
    for line in (result.stdout or "").splitlines():
        match = re.match(r'^"([^"]*)"', line.strip())
        if match and match.group(1).strip().lower() == target:
            return True
    return False


def _kill_process_tree(process_name: str) -> None:
    """taskkill /F /T /IM <processName>: убивает процесс и всё его дерево.
    Код возврата не решаем (128 = уже не запущен) — результат проверки
    отдельным вызовом _tasklist_running у вызывающей стороны."""
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/IM", process_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _wait_process_gone(process_name: str, timeout_s: float = 10.0) -> bool:
    """Ждёт, пока процесс реально исчезнет из tasklist (до timeout_s секунд,
    опрос каждые 0.5 с). True — ресурсы освобождены."""
    deadline = time.monotonic() + timeout_s
    while True:
        if not _tasklist_running(process_name):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _run_stop_command(command: str, timeout_s: float = 10.0) -> bool:
    """Выполняет stopCommand пресета через shell (например, «lms unload --all»
    для LM Studio) — мягкая остановка без убийства процесса. Окно консоли не
    показываем (CREATE_NO_WINDOW): команда короткая и служебная. Код возврата
    не решаем: команда остановки могла легитимно вернуть ненулевой код
    (например, «модели не загружены») — важно лишь, что она завершилась
    внутри таймаута. True — команда отработала за timeout_s секунд."""
    cmd = command.strip()
    if not cmd:
        return False
    try:
        subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _engine_stop_sequence(
    process_name: str,
    stop_command: str,
    kill_wait_s: float = 10.0,
) -> dict[str, Any]:
    """Единая последовательность остановки движка (блокирующая — вызывается
    через run_in_threadpool):
    1. если задан stopCommand — сначала выполняем его (мягкая остановка,
       таймаут 10 с);
    2. если processName задан И процесс всё ещё висит после stopCommand —
       принудительно taskkill /F /T /IM и ждём исчезновения (kill_wait_s).
    Возвращает {"wasRunning", "stopped", "killed", "stopCommandDone"}."""
    was_running = bool(process_name) and _tasklist_running(process_name)
    stop_command_done = _run_stop_command(stop_command) if stop_command else False
    killed = False
    stopped = True
    if process_name:
        if _tasklist_running(process_name):
            _kill_process_tree(process_name)
            killed = True
            stopped = _wait_process_gone(process_name, kill_wait_s)
    else:
        # Процесс не задан — состояние проверяем только по факту отработки
        # команды остановки.
        stopped = stop_command_done
    return {
        "wasRunning": was_running,
        "stopped": stopped,
        "killed": killed,
        "stopCommandDone": stop_command_done,
    }


# Все процессы семейства LM Studio / Bionic: GUI («LM Studio.exe» или
# ребрендинговый «bionic.exe») плюс служебный lms.exe (server host).
_LMS_FAMILY_PROCESS_NAMES = ("LM Studio.exe", "bionic.exe", "lms.exe")


def _is_lmstudio_target(process_name: str, base_url: str, engine: str) -> bool:
    """Относится ли цель остановки к семейству LM Studio/Bionic: явная
    подсказка engine, порт 1234 в baseUrl или processName из списка
    семейства."""
    if _detect_engine_kind(base_url, engine) == "lmstudio":
        return True
    return str(process_name or "").strip().casefold() in {
        name.casefold() for name in _LMS_FAMILY_PROCESS_NAMES
    }


def _port_listening(port: int | None) -> bool:
    """Слушает ли порт что-либо (синхронный зонд, таймаут 0.5 с): жив ли
    движок (LM Studio/Bionic, хост Strata). Нужно, чтобы не запускать lms CLI
    при выключенном сервисе: ЛЮБАЯ команда lms (ls/ps/unload/load/server
    status) при остановке сама поднимает headless-сервис Bionic
    («Starting local model service...»), и процесс «воскрешается» сразу
    после остановки."""
    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def _lmstudio_full_stop(
    stop_command: str = "", kill_wait_s: float = 10.0, base_url: str = ""
) -> dict[str, Any]:
    """Расширенная остановка семейства LM Studio/Bionic (блокирующая):
    1. stopCommand пресета (если задан — например, «lms unload --all»);
    2. <lms> unload --all и <lms> server stop — полный путь к lms.exe через
       _find_lms_exe (команды не зависят от PATH серверного процесса);
    3. taskkill /F /T /IM для ВСЕХ: «LM Studio.exe», «bionic.exe», «lms.exe»
       + ожидание исчезновения процессов (GPU/память реально освобождены).

    Если процессов семейства и слушающего порт сервера НЕТ — выходим сразу,
    не трогая stopCommand/lms CLI: при выключенном сервисе любая такая команда
    сама поднимает Bionic, и процесс воскресал бы сразу после остановки.
    Возвращает тот же формат, что _engine_stop_sequence:
    {"wasRunning", "stopped", "killed", "stopCommandDone"}."""
    was_running = any(_tasklist_running(name) for name in _LMS_FAMILY_PROCESS_NAMES)
    server_up = _port_listening(_url_port(base_url) or 1234)
    if not was_running and not server_up:
        return {
            "wasRunning": False,
            "stopped": True,
            "killed": False,
            "stopCommandDone": False,
        }
    stop_command_done = _run_stop_command(stop_command) if stop_command else False
    lms_commands_done = False
    if server_up:
        try:
            lms_exe = _find_lms_exe()
        except LLMError:
            lms_exe = None
        if lms_exe:
            for lms_args in (["unload", "--all"], ["server", "stop"]):
                try:
                    subprocess.run(
                        [str(lms_exe), *lms_args],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=15,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    lms_commands_done = True
                except (OSError, subprocess.TimeoutExpired):
                    continue
    killed = False
    stopped = True
    for name in _LMS_FAMILY_PROCESS_NAMES:
        if _tasklist_running(name):
            _kill_process_tree(name)
            killed = True
            if not _wait_process_gone(name, kill_wait_s):
                stopped = False
    return {
        "wasRunning": was_running,
        "stopped": stopped,
        "killed": killed,
        "stopCommandDone": stop_command_done or lms_commands_done,
    }


def _spawn_engine_console(command: str) -> None:
    """Запускает движок в НОВОМ окне консоли (CREATE_NEW_CONSOLE): процесс
    переживает и закрытие LAS, и перезапуск сервера. stdout/stderr НЕ
    перенаправляем (None): движок (basalt.exe, LM Studio и любой другой)
    печатает живые логи — tok/s и прогресс загрузки — прямо в это новое окно
    консоли (при DEVNULL окно открывалось бы абсолютно пустым). close_fds=True —
    унаследованные дескрипторы сервера в дочерний процесс не утекают."""
    cmd = command.strip()
    if not cmd:
        raise HTTPException(400, "Для пресета не задана команда запуска (startCommand)")
    spawn_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": None,
        "stderr": None,
        "creationflags": getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        "close_fds": True,
    }
    try:
        if cmd.strip('"').lower().endswith((".bat", ".cmd")):
            subprocess.Popen(["cmd.exe", "/c", cmd], **spawn_kwargs)
        else:
            subprocess.Popen(cmd, shell=True, **spawn_kwargs)
    except OSError as exc:
        raise HTTPException(500, f"Не удалось запустить движок: {exc}") from exc


ENGINE_READY_TIMEOUT_S = 25.0


async def _wait_engine_ready(base_url: str) -> dict[str, Any]:
    """Опрашивает <baseUrl>/models до 25 секунд (~раз в секунду, таймаут
    запроса 2 с). Любой HTTP-ответ движка (даже 4xx/5xx) означает, что порт
    уже слушает и движок поднялся; число моделей берём из JSON-массива
    "data", если ответ парсится."""
    models_url = f"{normalize_base_url(base_url)}/models"
    deadline = time.monotonic() + ENGINE_READY_TIMEOUT_S
    async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
        while True:
            try:
                response = await client.get(models_url)
                model_count = 0
                try:
                    payload = response.json()
                    items = payload.get("data") if isinstance(payload, dict) else None
                    if isinstance(items, list):
                        model_count = len(items)
                except ValueError:
                    pass
                return {"ready": True, "modelCount": model_count}
            except httpx.HTTPError:
                if time.monotonic() >= deadline:
                    return {"ready": False, "modelCount": 0}
                await asyncio.sleep(1.0)


@router.post("/settings/engine/start")
async def engine_start(payload: EngineStartBody, request: Request) -> dict[str, Any]:
    """Запускает локальный движок: перед запуском сначала освобождаем ресурсы —
    для семейства LM Studio/Bionic выполняем расширенный stop (lms unload --all
    + lms server stop, затем taskkill всех «LM Studio.exe»/«bionic.exe»/
    «lms.exe»); для прочих движков — stopCommand пресета (мягкая остановка,
    10 с) и taskkill по processName, если процесс ещё висит; после этого
    стартуем startCommand в новом окне консоли (живые логи tok/s — прямо в это
    окно) и ждём готовности /v1/models (до 25 с)."""
    _require_engine_auth(request)
    command = (payload.startCommand or "").strip()
    if not command:
        raise HTTPException(400, "Для пресета не задана команда запуска (startCommand)")
    process_name = _sanitize_process_name(payload.processName or "")
    stop_command = (payload.stopCommand or "").strip()
    base_url = (payload.baseUrl or "").strip()
    if not base_url:
        raise HTTPException(400, "Не задан Base URL движка")
    try:
        normalize_base_url(base_url)
    except LLMError as exc:
        raise HTTPException(400, str(exc)) from exc

    lmstudio_target = _is_lmstudio_target(process_name, base_url, payload.engine or "")
    stopped_previous = False
    if lmstudio_target or process_name or stop_command:
        if lmstudio_target:
            status = await run_in_threadpool(
                _lmstudio_full_stop, stop_command, 8.0, base_url
            )
        else:
            status = await run_in_threadpool(
                _engine_stop_sequence, process_name, stop_command, 8.0
            )
        stopped_previous = status["wasRunning"] and status["stopped"]
        target_name = process_name or "прошлый движок LM Studio/Bionic"
        if lmstudio_target or process_name:
            if not status["stopped"]:
                raise HTTPException(
                    500, f"Не удалось остановить {target_name} перед запуском нового движка"
                )
    await run_in_threadpool(_spawn_engine_console, command)
    readiness = await _wait_engine_ready(base_url)
    return {
        "ok": True,
        "processName": process_name or None,
        "stoppedPrevious": stopped_previous,
        "ready": readiness["ready"],
        "modelCount": readiness["modelCount"],
    }


@router.post("/settings/engine/stop")
async def engine_stop(payload: EngineStopBody, request: Request) -> dict[str, Any]:
    """Останавливает локальный движок гибко. Для семейства LM Studio/Bionic
    (подсказка engine, порт 1234 или processName из списка семейства):
    сначала stopCommand пресета + <lms> unload --all + <lms> server stop
    (полный путь к lms.exe), затем taskkill /F /T /IM для ВСЕХ процессов
    «LM Studio.exe», «bionic.exe», «lms.exe» с проверкой по tasklist.
    Для прочих движков — stopCommand (таймаут 10 с) и taskkill по
    processName, если процесс всё ещё висит."""
    _require_engine_auth(request)
    process_name = _sanitize_process_name(payload.processName or "")
    stop_command = (payload.stopCommand or "").strip()
    base_url = (payload.baseUrl or "").strip()
    if not process_name and not stop_command and not (payload.engine or "").strip():
        raise HTTPException(
            400,
            "Для пресета не задано ни имя процесса (processName), "
            "ни команда остановки (stopCommand)",
        )
    if _is_lmstudio_target(process_name, base_url, payload.engine or ""):
        status = await run_in_threadpool(
            _lmstudio_full_stop, stop_command, 10.0, base_url
        )
    else:
        status = await run_in_threadpool(_engine_stop_sequence, process_name, stop_command)
    if not status["wasRunning"]:
        return {
            "ok": True,
            "wasRunning": False,
            "stopped": False,
            "resourcesReleased": True,
            "stopCommandDone": status["stopCommandDone"],
            "killed": status["killed"],
        }
    stopped = status["stopped"]
    return {
        "ok": stopped,
        "wasRunning": True,
        "stopped": stopped,
        "resourcesReleased": stopped,
        "stopCommandDone": status["stopCommandDone"],
        "killed": status["killed"],
    }


# ─── Единый каталог чат-моделей (в памяти + на диске) и ручной Load/Unload ──
# Каталог объединяет два источника: модели, загруженные в память движка
# (GET /v1/models), и модели, установленные на диске (LM Studio — через
# «lms ls --json»; Basalt — папка C:\Tools\Basalt: *.basalt-файлы и конфиги
# basalt*.json; Strata — конфиги strata-*.json в install-директориях
# (model_name) и папка <data_dir>\Models: *.gguf / *.strata). Не-чат модели
# (эмбеддинги, whisper, tts, rerank, mmproj) исключаются из обоих источников.
# GET /settings/models/catalog — read-only (без PIN, как /api/llm/models);
# POST load/unload защищены PIN-сессией (_require_engine_auth, 401 PIN_REQUIRED
# без входа).

BASALT_DIR = Path(r"C:\Tools\Basalt")

# Strata: desktop-приложение strata-desktop.exe поднимает Node host на порту
# 47831 (OpenAI-совместимый API; /v1/models отдаёт только загруженные
# инстансы). Каталог на диске: конфиги strata-*.json в install-директориях
# (ключ model_name — тот самый id, что host отдаёт в /v1/models) + папка
# <data_dir>\Models. Пути берём из app-settings.json (%LOCALAPPDATA%\Strata);
# fallback — %LOCALAPPDATA%\Strata\install и ~/Documents/Strata.
STRATA_PORT = 47831
STRATA_APP_DIR = Path(
    os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
) / "Strata"
STRATA_SETTINGS_FILE = STRATA_APP_DIR / "app-settings.json"
# Лаунчер хоста: strata-desktop.exe поднимает Node host (порт 47831) —
# автозапуск при выключенном хосте для удалённой загрузки моделей.
STRATA_EXE = Path(
    os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
) / "Programs" / "Strata" / "strata-desktop.exe"
# Имя процесса лаунчера Strata: по нему (и порту 47831) определяем, что
# движок работает, даже если /v1/models ещё пуст (идёт загрузка модели).
STRATA_PROCESS_NAME = STRATA_EXE.name
# Multipart-суффикс gguf: Qwen...-00001-of-00002 → Qwen... (части сворачиваем
# в одну модель).
_STRATA_MULTIPART_RE = re.compile(r"-\d{5}-of-\d{5}$")

# Расширенный список маркеров для дисковых моделей LM Studio (применяется к
# modelKey/path): к общим не-чат маркерам добавляются специфичные
# (bge-/nomic-embed/e5-/minilm — эмбеддинги; audio/asr — речь).
_LMS_NON_CHAT_MARKERS = (
    "embed",
    "bge-",
    "nomic-embed",
    "e5-",
    "minilm",
    "whisper",
    "faster-whisper",
    "audio",
    "tts",
    "asr",
    "rerank",
    "mmproj",
)

_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._\-/:@+ ]+$")

# Внутренний API LM Studio/Bionic — GET {baseUrl}/api/v0/models: ВСЕ модели на
# диске с реальным состоянием («loaded»/«not-loaded»), типом (vlm/llm/
# embeddings/…) и максимумом контекста. В отличие от lms CLI (ls/ps/unload при
# выключенном сервисе сами поднимают headless-сервис Bionic — процесс
# «воскрешается»), это чистый HTTP: безопасен и при выключенном движке.
# Последний успешный снимок кэшируется в data/lms_models_cache.json — из него
# каталог отдаётся, когда движок выключен.
_LMS_V0_NON_CHAT_TYPES = frozenset(
    {"embeddings", "transcription", "tts", "rerank", "audio", "stt"}
)
LMS_MODELS_CACHE_FILE = DATA_DIR / "lms_models_cache.json"


def _sanitize_model_id(value: str) -> str:
    """id модели для «lms load»: только безопасные символы. subprocess
    вызывается list-формой (без shell), но id — внешний идентификатор из
    каталога, поэтому проверяем его регуляркой."""
    model_id = str(value or "").strip()
    if not model_id:
        raise HTTPException(400, "Не задан id модели (modelId)")
    if not _MODEL_ID_RE.match(model_id):
        raise HTTPException(
            400,
            "Некорректный id модели (modelId): допустимы буквы, цифры, "
            ". _ - / : @ + пробел",
        )
    return model_id


def _detect_engine_kind(base_url: str, engine: str = "") -> str:
    """Тип движка: «lmstudio» | «basalt» | «strata» | "" (неизвестен).
    Приоритет — явная подсказка engine с фронтенда (id пресета движка);
    fallback — угадашка по порту в baseUrl (1234 → LM Studio, 8080 → Basalt,
    47831 → Strata)."""
    hint = str(engine or "").strip().casefold().replace("_", "-")
    if hint in ("lmstudio", "lm-studio", "lm studio"):
        return "lmstudio"
    if hint == "basalt":
        return "basalt"
    if hint == "strata":
        return "strata"
    port_match = re.search(r":(\d{2,5})(?=[/?#]|$)", base_url or "")
    if port_match:
        port = int(port_match.group(1))
        if port == 1234:
            return "lmstudio"
        if port == 8080:
            return "basalt"
        if port == STRATA_PORT:
            return "strata"
    return ""


def _url_port(base_url: str) -> int | None:
    """Номер порта из baseUrl (или None)."""
    match = re.search(r":(\d{2,5})(?=[/?#]|$)", base_url or "")
    return int(match.group(1)) if match else None


# ─── Поиск lms.exe (LM Studio / Bionic) ─────────────────────────────────────
# lms.exe не всегда в PATH серверного процесса: ищем по трём источникам
# (PATH → стандартный ~/.lmstudio/bin → вывод из пути запущенных процессов
# Bionic.exe / LM Studio.exe) и кэшируем первый найденный бинарник.

_LMS_EXE_CACHE: Path | None = None


def _running_process_paths(process_names: tuple[str, ...]) -> list[Path]:
    """Пути исполняемых файлов запущенных процессов (PowerShell CIM; только
    Windows). Пустой список, если processes нет или запрос не отработал."""
    if os.name != "nt" or not process_names:
        return []
    names = " OR ".join(f"Name='{name}'" for name in process_names)
    script = (
        "Get-CimInstance Win32_Process "
        f'-Filter "{names}" | ForEach-Object {{ $_.ExecutablePath }}'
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
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    paths: list[Path] = []
    for line in (result.stdout or "").splitlines():
        candidate = line.strip()
        if candidate and Path(candidate).is_file():
            paths.append(Path(candidate))
    return paths


def _find_lms_exe() -> Path:
    """Полный путь к lms.exe. Ищем: (1) PATH (shutil.which), (2) стандартное
    размещение %USERPROFILE%\\.lmstudio\\bin\\lms.exe, (3) внутри каталога
    запущенных процессов Bionic.exe / «LM Studio.exe» (Bionic кладёт CLI в
    resources\\app\\.webpack-bionic\\). Первый существующий файл кэшируется;
    если ничего не найдено — LLMError 500."""
    global _LMS_EXE_CACHE
    if _LMS_EXE_CACHE is not None and _LMS_EXE_CACHE.is_file():
        return _LMS_EXE_CACHE
    candidates: list[Path] = []
    for exe in ("lms", "lms.exe"):
        found = shutil.which(exe)
        if found:
            candidates.append(Path(found))
    candidates.append(Path.home() / ".lmstudio" / "bin" / "lms.exe")
    for process_path in _running_process_paths(("bionic.exe", "LM Studio.exe")):
        directory = process_path.parent
        candidates.extend(
            [
                directory / "resources" / "app" / ".webpack-bionic" / "lms.exe",
                directory / "resources" / "app" / ".webpack" / "lms.exe",
                directory / "resources" / "cli" / "lms.exe",
                directory / "lms.exe",
            ]
        )
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).casefold()
        if key in seen:
            continue
        seen.add(key)
        try:
            if candidate.is_file():
                _LMS_EXE_CACHE = candidate
                return candidate
        except OSError:
            continue
    raise LLMError(
        "lms CLI не найден: установите LM Studio/Bionic, добавьте lms.exe в PATH "
        "или проверьте %USERPROFILE%\\.lmstudio\\bin\\lms.exe",
        500,
    )


def _lms_cli(args: list[str], timeout_s: float = 20.0) -> subprocess.CompletedProcess:
    """Запускает lms CLI (list-форма, без shell — безопасно для аргументов).
    Путь к lms.exe резолвится через _find_lms_exe (PATH / ~/.lmstudio/bin /
    каталог запущенного Bionic/LM Studio); окно консоли не показываем
    (CREATE_NO_WINDOW): команда короткая и служебная."""
    lms_path = str(_find_lms_exe())
    try:
        return subprocess.run(
            [lms_path, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise LLMError(
            f"Команда lms {' '.join(args)} не завершилась за {timeout_s:.0f} секунд",
            504,
        ) from exc
    except OSError as exc:
        raise LLMError(f"Не удалось запустить lms: {exc}", 500) from exc


def _lms_ls_disk_models() -> list[dict[str, Any]]:
    """Чат-модели, установленные на диске в LM Studio («lms ls --json»,
    таймаут 10 с — первому запуску CLI нужно время, без окна консоли; команда
    читает диск и работает даже при выключенном сервере на порту 1234).
    Исключаем type != "llm" и записи с не-чат маркерами в modelKey/path
    (embed, bge-, nomic-embed, e5-, minilm, whisper, faster-whisper, audio,
    tts, asr, rerank, mmproj)."""
    result = _lms_cli(["ls", "--json"], timeout_s=10.0)
    stdout = (result.stdout or "").strip()
    if result.returncode != 0 or not stdout:
        detail = (result.stderr or "").strip()[:300]
        raise LLMError(detail or "lms ls вернул пустой результат", 502)
    try:
        entries = json.loads(stdout)
    except ValueError as exc:
        raise LLMError("lms ls --json вернул не JSON", 502) from exc
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("type") or "").strip().casefold() != "llm":
                continue
            model_id = str(entry.get("modelKey") or "").strip()
            if not model_id:
                continue
            haystack = " ".join(
                str(entry.get(key) or "")
                for key in ("modelKey", "path", "indexedModelIdentifier")
            ).casefold()
            if any(marker in haystack for marker in _LMS_NON_CHAT_MARKERS):
                continue
            if model_id.casefold() in seen:
                continue
            seen.add(model_id.casefold())
            items.append(
                {
                    "id": model_id,
                    "name": str(entry.get("displayName") or "").strip() or model_id,
                }
            )
    items.sort(key=lambda item: item["id"].casefold())
    return items


async def _lms_v0_models(base_url: str) -> list[Any] | None:
    """GET {origin}/api/v0/models — список ВСЕХ моделей LM Studio на диске
    (state/type/max_context_length). Внутренний API живёт в корне сервера,
    НЕ под /v1 (normalize_base_url добавляет /v1 — берём только
    scheme://host:port). None — сервер недоступен, эндпоинта нет или ответ
    не распарсился."""
    try:
        normalized = normalize_base_url(base_url)
    except LLMError:
        return None
    parsed = urlparse(normalized)
    api_url = f"{parsed.scheme}://{parsed.netloc}/api/v0/models"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0)) as client:
            response = await client.get(api_url)
        if response.status_code >= 400:
            return None
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    entries = payload.get("data") if isinstance(payload, dict) else None
    return entries if isinstance(entries, list) else None


def _lms_v0_catalog_entries(
    entries: list[Any], force_unloaded: bool = False
) -> list[dict[str, Any]]:
    """Записи /api/v0/models → элементы единого каталога: ● загружены в память
    (state == "loaded"), ○ на диске; сортировка — загруженные первыми, затем
    по алфавиту. Не-чат типы (embeddings, transcription, tts, rerank, audio)
    и id с не-чат маркерами отсеиваются. force_unloaded — отдаём кэш при
    выключенном движке: в памяти ничего быть не может."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = str(entry.get("id") or "").strip()
        if not model_id or model_id.casefold() in seen:
            continue
        model_type = str(entry.get("type") or "").strip().casefold()
        if model_type in _LMS_V0_NON_CHAT_TYPES or is_non_chat_model(model_id):
            continue
        seen.add(model_id.casefold())
        state = str(entry.get("state") or "").strip().casefold()
        profile = model_thinking_profile(model_id)
        items.append(
            {
                "id": model_id,
                "name": model_id,
                "loaded": (not force_unloaded) and state == "loaded",
                "contextLength": entry.get("max_context_length"),
                "thinkingLevels": profile["thinkingLevels"],
                "nativeXhigh": profile["nativeXhigh"],
            }
        )
    items.sort(key=lambda item: (not item["loaded"], str(item["id"]).casefold()))
    return items


def _save_lms_models_cache(entries: list[Any]) -> None:
    """Сохраняет последний снимок /api/v0/models (для каталога при выключенном
    движке). Ошибки диска не критичны — молча пропускаем."""
    try:
        atomic_write_json(
            LMS_MODELS_CACHE_FILE, {"savedAt": utc_now_iso(), "entries": entries}
        )
    except OSError:
        pass


def _load_lms_models_cache() -> list[Any]:
    """Последний закэшированный снимок /api/v0/models (пустой список, если
    кэша нет или он повреждён)."""
    try:
        data = json.loads(LMS_MODELS_CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, list) else []


def _basalt_config_files() -> list[Path]:
    """Конфиги Basalt (basalt*.json без *.totals.json — в них нет ключа
    "models"). Пустой список, если папка Basalt отсутствует."""
    if not BASALT_DIR.is_dir():
        return []
    return [
        path
        for path in sorted(BASALT_DIR.glob("basalt*.json"))
        if not path.name.endswith(".totals.json")
    ]


def _basalt_disk_models() -> list[dict[str, Any]]:
    """Модели Basalt на диске: alias из конфигов basalt*.json (совпадают с
    /v1/models) + имена *.basalt-файлов из models/, на которые ни один
    конфиг не ссылается. Дедуп по casefold, не-чат id отсеиваются."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(model_id: str) -> None:
        folded = model_id.casefold()
        if not folded or folded in seen or is_non_chat_model(model_id):
            return
        seen.add(folded)
        items.append({"id": model_id, "name": model_id})

    referenced_stems: set[str] = set()
    for config_path in _basalt_config_files():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            continue
        for entry in models:
            if not isinstance(entry, dict):
                continue
            stem = Path(str(entry.get("model") or "")).stem
            if stem:
                referenced_stems.add(stem.casefold())
            alias = str(entry.get("alias") or "").strip()
            if alias:
                _add(alias)
    models_dir = BASALT_DIR / "models"
    if models_dir.is_dir():
        for model_file in sorted(models_dir.glob("*.basalt")):
            if model_file.stem.casefold() not in referenced_stems:
                _add(model_file.stem)
    items.sort(key=lambda item: item["id"].casefold())
    return items


def _basalt_expected_served_ids(model_id: str) -> list[str]:
    """Id, под которыми модель Basalt появится в /v1/models: сервер отдаёт
    alias из конфига, а не имя файла. Для id-алиаса возвращаем его сам; для
    имени *.basalt-файла — alias конфига, ссылающегося на этот файл."""
    folded = model_id.casefold()
    expected: list[str] = []
    for config_path in _basalt_config_files():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            continue
        for entry in models:
            if not isinstance(entry, dict):
                continue
            alias = str(entry.get("alias") or "").strip()
            stem = Path(str(entry.get("model") or "")).stem
            if folded == alias.casefold() or (stem and folded == stem.casefold()):
                for candidate in (alias, stem):
                    if candidate and candidate.casefold() not in {
                        item.casefold() for item in expected
                    }:
                        expected.append(candidate)
    if not expected:
        expected.append(model_id)
    return expected


def _basalt_config_entry(model_id: str) -> tuple[Path, dict[str, Any]] | None:
    """(путь конфига, запись модели) из basalt*.json по id модели: id
    сравнивается case-insensitive с alias и со stem файла из поля "model"."""
    folded = model_id.casefold()
    for config_path in _basalt_config_files():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            continue
        for entry in models:
            if not isinstance(entry, dict):
                continue
            alias = str(entry.get("alias") or "").strip()
            stem = Path(str(entry.get("model") or "")).stem
            if folded == alias.casefold() or (stem and folded == stem.casefold()):
                return config_path, entry
    return None


# «--config basalt_config.json» внутри start_basalt*.bat: имя конфига после
# флага (до конца строки или кавычки).
_BASALT_CONFIG_ARG_RE = re.compile(r"--config\s+([^\s\"]+)")


def _basalt_launcher_for_config(config_path: Path) -> Path | None:
    """Лаунчер start_basalt*.bat, поднимающий указанный конфиг: аргумент
    --config внутри батника сравнивается с именем конфига case-insensitive.
    None — если батника с такой ссылкой нет."""
    if not BASALT_DIR.is_dir():
        return None
    target = config_path.name.casefold()
    for launcher in sorted(BASALT_DIR.glob("start_basalt*.bat")):
        try:
            text = launcher.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = _BASALT_CONFIG_ARG_RE.search(text)
        if match and Path(match.group(1)).name.casefold() == target:
            return launcher
    return None


def _basalt_derive_config_and_launcher(
    model_id: str, base_url: str
) -> tuple[Path, Path] | None:
    """Для stem файла models/*.basalt, на который не ссылается ни один
    конфиг, выводит пару basalt_<stem>.json + start_basalt_<stem>.bat:
    тюнинг копируется из первой записи модели первого найденного конфига
    (без model/alias), alias = stem, версия — из конфига-источника, порт —
    из baseUrl или 8080. Существующие файлы НЕ перезаписываются; None —
    если stem не найден в models/ или не откуда брать тюнинг. Производный
    конфиг попадает в _basalt_config_files() (глоб basalt*.json), поэтому
    последующие сканы каталога видят его как обычную запись (alias = stem)."""
    folded = model_id.casefold()
    stem = ""
    models_dir = BASALT_DIR / "models"
    if models_dir.is_dir():
        for model_file in sorted(models_dir.glob("*.basalt")):
            if (
                model_file.stem.casefold() == folded
                or model_file.name.casefold() == folded
            ):
                stem = model_file.stem
                break
    if not stem:
        return None
    tuning: dict[str, Any] = {}
    version: Any = 2
    for config_path in _basalt_config_files():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("version") is not None:
            version = data["version"]
        models = data.get("models")
        if isinstance(models, list):
            for entry in models:
                if isinstance(entry, dict):
                    tuning = {
                        key: value
                        for key, value in entry.items()
                        if key not in ("model", "alias")
                    }
                    break
        if tuning:
            break
    if not tuning:
        return None
    config_path = BASALT_DIR / f"basalt_{stem}.json"
    launcher_path = BASALT_DIR / f"start_basalt_{stem}.bat"
    if not config_path.exists():
        config_data: dict[str, Any] = {
            "version": version,
            "models": [{"model": f"models/{stem}.basalt", "alias": stem, **tuning}],
            "server": {"port": _url_port(base_url) or 8080},
        }
        config_path.write_text(
            json.dumps(config_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if not launcher_path.exists():
        title = re.sub(r"[^A-Za-z0-9._-]", "-", stem)
        launcher_path.write_text(
            "\r\n".join(
                (
                    "@echo off",
                    f"title Basalt Server - {title}",
                    f"cd /d {BASALT_DIR}",
                    f".\\bin\\basalt.exe serve --config {config_path.name}",
                )
            )
            + "\r\n",
            encoding="ascii",
            errors="replace",
        )
    return config_path, launcher_path


def _strata_app_settings() -> dict[str, Any]:
    """Содержимое app-settings.json (%LOCALAPPDATA%\\Strata): data_dir
    (хранилище моделей) и installs (директории установок Strata). Пустой
    словарь, если файла нет или он повреждён."""
    try:
        data = json.loads(STRATA_SETTINGS_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _strata_install_dirs() -> list[Path]:
    """Директории установок Strata: из app-settings.json ("installs");
    fallback — %LOCALAPPDATA%\\Strata\\install. Только существующие папки,
    дубли (casefold) отбрасываются."""
    candidates: list[str] = []
    installs = _strata_app_settings().get("installs")
    if isinstance(installs, list):
        candidates.extend(str(item) for item in installs if str(item or "").strip())
    candidates.append(str(STRATA_APP_DIR / "install"))
    dirs: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        path = Path(candidate)
        folded = str(path).casefold()
        if folded in seen:
            continue
        seen.add(folded)
        if path.is_dir():
            dirs.append(path)
    return dirs


def _strata_models_dir() -> Path:
    """Папка моделей Strata на диске: <data_dir>\\Models из app-settings.json;
    fallback — ~/Documents/Strata/Models."""
    data_dir = str(_strata_app_settings().get("data_dir") or "").strip()
    base = Path(data_dir) if data_dir else Path.home() / "Documents" / "Strata"
    return base / "Models"


def _strata_config_files() -> list[Path]:
    """Конфиги моделей Strata (strata-*.json в install-директориях; *.json.bak
    и *.log под маску не попадают). Пустой список, если установок нет."""
    files: list[Path] = []
    for install_dir in _strata_install_dirs():
        files.extend(sorted(install_dir.glob("strata-*.json")))
    return files


def _strata_config_records() -> list[dict[str, Any]]:
    """Распарсенные конфиги strata-*.json (список словарей)."""
    records: list[dict[str, Any]] = []
    for config_path in _strata_config_files():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            records.append(data)
    return records


def _strata_disk_models() -> list[dict[str, Any]]:
    """Модели Strata на диске (работает и при выключенном приложении):
    1. model_name из конфигов strata-*.json — это ровно те id, которые host
       отдаёт в /v1/models при загруженном инстансе;
    2. подпапки <data_dir>\\Models и файлы верхнего уровня *.gguf / *.strata,
       на которые ни один конфиг не ссылается (multipart-части сворачиваем
       по суффиксу -00001-of-00002; скрытые папки вроде .v3-update — нет).
    Дедуп по casefold, не-чат модели (эмбеддинги, whisper, tts, rerank,
    mmproj) отсеиваются. *.done-маркеры под маски *.gguf/*.strata не
    попадают."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(model_id: str) -> None:
        folded = model_id.casefold()
        if not folded or folded in seen or is_non_chat_model(model_id):
            return
        seen.add(folded)
        items.append({"id": model_id, "name": model_id})

    # Абсолютные пути, на которые ссылается конфиг (args + qwen4_mtp):
    # файлы/папки моделей, уже покрытые конфигом, отдельно не добавляем.
    # Windows-пути в конфигах могут быть в любом регистре («models» vs
    # «Models») — сравниваем через casefold.
    referenced: set[str] = set()
    for record in _strata_config_records():
        model_name = str(record.get("model_name") or "").strip()
        if model_name:
            _add(model_name)
        args = record.get("args")
        if isinstance(args, list):
            for arg in args:
                value = str(arg or "").strip()
                if re.match(r"^[A-Za-z]:[\\/]", value):
                    referenced.add(value.casefold())
        mtp = str(record.get("qwen4_mtp") or "").strip()
        if mtp:
            referenced.add(mtp.casefold())

    models_dir = _strata_models_dir()
    if models_dir.is_dir():
        for child in sorted(models_dir.iterdir()):
            try:
                if child.is_dir():
                    if child.name.startswith("."):
                        continue
                    prefix = str(child).casefold() + "\\"
                    if any(path.startswith(prefix) for path in referenced):
                        continue
                    _add(child.name)
                elif child.suffix.casefold() in (".gguf", ".strata"):
                    if str(child).casefold() in referenced:
                        continue
                    _add(_STRATA_MULTIPART_RE.sub("", child.stem))
            except OSError:
                continue
    items.sort(key=lambda item: item["id"].casefold())
    return items


def _merge_model_catalog(
    loaded_items: list[dict[str, Any]], disk_items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Сводный каталог: сначала загруженные в память (loaded=true), затем
    дисковые (loaded=false); внутри групп — по алфавиту, дедуп по id
    (casefold, в памяти побеждает диск). Для дисковых моделей thinking-уровни
    берём из model_thinking_profile (как в /api/llm/models)."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in sorted(
        loaded_items, key=lambda entry: str(entry.get("id") or "").casefold()
    ):
        model_id = str(item.get("id") or "").strip()
        if not model_id or model_id.casefold() in seen:
            continue
        seen.add(model_id.casefold())
        merged.append(
            {
                "id": model_id,
                "name": str(item.get("name") or model_id),
                "loaded": True,
                "contextLength": item.get("contextLength"),
                "thinkingLevels": item.get("thinkingLevels") or [],
                "nativeXhigh": bool(item.get("nativeXhigh")),
            }
        )
    for item in disk_items:
        model_id = str(item.get("id") or "").strip()
        if not model_id or model_id.casefold() in seen:
            continue
        seen.add(model_id.casefold())
        profile = model_thinking_profile(model_id)
        merged.append(
            {
                "id": model_id,
                "name": str(item.get("name") or model_id),
                "loaded": False,
                "contextLength": None,
                "thinkingLevels": profile["thinkingLevels"],
                "nativeXhigh": profile["nativeXhigh"],
            }
        )
    return merged


def _strata_merge_catalog(
    loaded_items: list[dict[str, Any]], disk_items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Каталог Strata: /v1/models отдаёт stem конфига («iq3_s»), а дисковый
    каталог — model_name («qwen3.8-flash-next-iq3_s»): точная дедупликация по
    id давала бы пару-дубликат (● stem + ○ полное имя) одной и той же модели.
    Сопоставляем загруженное с диском по нормализованному ключу (без префикса
    семейства — как sameModelName хоста) и сливаем в одну запись
    loaded=true: id/name берём дисковые (полное model_name — его фронтенд
    шлёт в запросах, хост резолвит оба варианта), thinking-уровни
    пересчитываем по дисковому id (у голого stem семейства нет — уровни были
    бы пустыми). Все дисковые варианты той же модели из списка ○ исключаются."""
    disk_by_key: dict[str, list[dict[str, Any]]] = {}
    for item in disk_items:
        key = _strata_model_key(str(item.get("id") or ""))
        if key:
            disk_by_key.setdefault(key, []).append(item)
    taken: set[str] = set()
    aligned: list[dict[str, Any]] = []
    for item in loaded_items:
        model_id = str(item.get("id") or "").strip()
        group = disk_by_key.get(_strata_model_key(model_id)) if model_id else None
        if not group:
            aligned.append(item)
            continue
        # Все дисковые варианты модели покрыты записью «в памяти».
        for disk_item in group:
            disk_id_cf = str(disk_item.get("id") or "").strip().casefold()
            if disk_id_cf:
                taken.add(disk_id_cf)
        # Отображаемый id — самый длинный дисковый (полное model_name, не stem).
        best = max(group, key=lambda entry: len(str(entry.get("id") or "")))
        disk_id = str(best.get("id") or "").strip()
        profile = model_thinking_profile(disk_id)
        aligned.append(
            {
                "id": disk_id,
                "name": str(best.get("name") or disk_id),
                "contextLength": item.get("contextLength"),
                "thinkingLevels": profile["thinkingLevels"],
                "nativeXhigh": profile["nativeXhigh"],
            }
        )
    remaining_disk = [
        item
        for item in disk_items
        if str(item.get("id") or "").strip().casefold() not in taken
    ]
    return _merge_model_catalog(aligned, remaining_disk)


async def _probe_models_endpoint(base_url: str) -> bool:
    """Отвечает ли /v1/models движка: любой HTTP-ответ (даже 4xx/5xx)
    означает, что сервер слушает порт."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
            await client.get(f"{normalize_base_url(base_url)}/models")
        return True
    except httpx.HTTPError:
        return False


async def _fetch_v1_model_ids(base_url: str, api_key: str | None = None) -> list[str]:
    """id моделей из /v1/models (пустой список, если сервер не отвечает).
    api_key — Bearer-заголовок: хост Strata (47831) при заданном в store
    serving.apiKey (пресет Strata: «strata-local») отвечает 401 «Invalid API
    key» на ЛЮБОЙ /v1/* без ключа — без Bearer список всегда пуст."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0)) as client:
            response = await client.get(
                f"{normalize_base_url(base_url)}/models", headers=headers
            )
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return []
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        items = payload.get("models") if isinstance(payload, dict) else None
    ids: list[str] = []
    for entry in items or []:
        if isinstance(entry, dict):
            model_id = str(entry.get("id") or "").strip()
            if model_id:
                ids.append(model_id)
        elif isinstance(entry, str) and entry.strip():
            ids.append(entry.strip())
    return ids


async def _wait_model_in_v1_models(
    base_url: str,
    model_ids: list[str],
    timeout_s: float,
    poll_s: float = 3.0,
    match_loose: bool = False,
    api_key: str | None = None,
) -> bool:
    """Опрашивает /v1/models, пока любая из model_ids не появится там (точное
    совпадение или префикс, без учёта регистра). Basalt грузит 34-гиговую
    модель несколько минут, поэтому таймауты здесь щедрые — не 25 с, как
    у готовности движка.

    match_loose=True — плюс нестрогая проверка: target является подстрокой
    served_id или наоборот. Нужно Strata: хост может отдать в /v1/models
    полный id (qwen3.8-flash-next-iq3_s) вместо stem конфига (iq3_s) и
    обратно — точное сравнение с одним идентификатором давало бы ложный
    таймаут у уже загруженной модели.

    api_key — Bearer для опроса: без него хост Strata отвечает 401 и
    /v1/models всегда пуст — ожидание обрывается ложным таймаутом даже
    у фактически загруженной модели."""
    folded_ids = [model_id.casefold() for model_id in model_ids if model_id]
    if not folded_ids:
        return False
    deadline = time.monotonic() + timeout_s
    while True:
        served = [
            item.casefold()
            for item in await _fetch_v1_model_ids(base_url, api_key=api_key)
        ]
        if any(
            served_id == target
            or served_id.startswith(target)
            or (match_loose and (target in served_id or served_id in target))
            for served_id in served
            for target in folded_ids
        ):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(poll_s)


_LMS_LOAD_TIMEOUT_S = 240.0


async def _lmstudio_load_model(base_url: str, model_id: str) -> dict[str, Any]:
    """Последовательность загрузки в LM Studio: убедиться, что сервер
    запущен (иначе «lms server start --port»), освободить ресурсы
    («lms unload --all»), загрузить модель («lms load <id> --yes») и дождаться
    появления модели в /v1/models (до 120 с)."""
    port = _url_port(base_url) or 1234
    if not await _probe_models_endpoint(base_url):
        await run_in_threadpool(
            _lms_cli, ["server", "start", "--port", str(port)], 60.0
        )
        deadline = time.monotonic() + 30.0
        while not await _probe_models_endpoint(base_url):
            if time.monotonic() >= deadline:
                raise LLMError("Сервер LM Studio не поднялся за 30 секунд", 504)
            await asyncio.sleep(1.0)
    # Сначала сверяемся с дисковым каталогом: не выгружать загруженную модель
    # из-за опечатки в id. Если сам lms ls не отработал — проверку пропускаем
    # (ошибку сообщит сам lms load).
    try:
        disk_ids = {
            str(item.get("id") or "").casefold()
            for item in await run_in_threadpool(_lms_ls_disk_models)
        }
    except LLMError:
        disk_ids = set()
    if disk_ids and model_id.casefold() not in disk_ids:
        raise HTTPException(
            400, f"Модель {model_id} не найдена на диске LM Studio (lms ls)"
        )
    await run_in_threadpool(_lms_cli, ["unload", "--all"], 30.0)
    result = await run_in_threadpool(
        _lms_cli, ["load", model_id, "--yes"], _LMS_LOAD_TIMEOUT_S
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:300]
        raise HTTPException(
            500, f"lms load завершился с ошибкой: {detail or f"код {result.returncode}"}"
        )
    loaded = await _wait_model_in_v1_models(base_url, [model_id], 120.0)
    return {"loaded": loaded}


async def _basalt_load_model(base_url: str, model_id: str) -> dict[str, Any]:
    """Загрузка модели в Basalt: находим лаунчер, добиваем старый basalt.exe
    (освобождаем VRAM и порт), запускаем лаунчер в новом окне консоли и ждём
    модель в /v1/models до 240 секунд — 34-гиговую модель Basalt грузит
    несколько минут. Выбор лаунчера: 1) конфиг basalt*.json, ссылающийся на
    модель (alias или stem *.basalt) → его start_basalt*.bat (аргумент
    --config); 2) для неописанного конфигами файла models/*.basalt — выводим
    пару basalt_<stem>.json + start_basalt_<stem>.bat; 3) страховка по имени
    (uncensored/Abliterated → start_basalt_uncensored.bat, иначе
    start_basalt.bat). Лаунчер ищем ДО остановки движка: при отсутствии
    лаунчера рабочий сервер не трогаем."""
    # Сверяемся с каталогом Basalt (alias в конфигах или models/*.basalt):
    # не убивать работающий движок ради неизвестного id.
    disk_ids = {
        str(item.get("id") or "").casefold()
        for item in await run_in_threadpool(_basalt_disk_models)
    }
    if model_id.casefold() not in disk_ids:
        raise HTTPException(
            400, f"Модель {model_id} не найдена в каталоге Basalt ({BASALT_DIR})"
        )
    folded = model_id.casefold()
    entry = await run_in_threadpool(_basalt_config_entry, model_id)
    script: Path | None = None
    if entry is not None:
        script = await run_in_threadpool(_basalt_launcher_for_config, entry[0])
    if script is None:
        derived = await run_in_threadpool(
            _basalt_derive_config_and_launcher, model_id, base_url
        )
        if derived is not None:
            script = derived[1]
    if script is None and ("uncensored" in folded or "ablated" in folded):
        script = BASALT_DIR / "start_basalt_uncensored.bat"
    if script is None:
        script = BASALT_DIR / "start_basalt.bat"
    if not script.is_file():
        raise LLMError(f"Не найден лаунчер Basalt: {script}", 500)
    stopped_previous = await run_in_threadpool(
        _engine_stop_sequence, "basalt.exe", "", 10.0
    )
    _spawn_engine_console(str(script))
    loaded = await _wait_model_in_v1_models(
        base_url, _basalt_expected_served_ids(model_id), 240.0
    )
    return {
        "loaded": loaded,
        "stoppedPrevious": bool(
            stopped_previous["wasRunning"] and stopped_previous["stopped"]
        ),
    }


# ─── Strata: удалённая загрузка/выгрузка моделей через Node host ────────────
# strata-desktop.exe поднимает Node host на порту 47831 (тот же baseUrl, что
# у каталога):
#   GET  /api/health                         — жив ли хост;
#   GET  /api/native                         — состояние: instances[] (id=uuid,
#                                              apiModelId, model=stem конфига,
#                                              status: loading|ready|error,
#                                              label), jobs[] (id, kind, state:
#                                              running|done|error, error),
#                                              installed.models[] (model=stem,
#                                              model_name);
#   POST /api/native/operations {kind:'load', args:{model:<stem>}}
#                                            — 202 + job; хост сам выгружает
#                                              ВСЕ инстансы и ждёт готовности
#                                              движка (до 600 с);
#   POST /api/native/instances/<uuid>/unload — выгрузка инстанса.
# Ошибки хоста — {error: "<текст>"} (409 — «движок занят», 400 — прочее).
# id в каталоге LAS — model_name из strata-*.json (например
# qwen3.8-flash-next-iq3_s), а аргумент load — stem конфига (iq3_s): маппинг
# через installed.models хоста либо конфиги на диске.

_STRATA_HOST_START_TIMEOUT_S = 60.0  # ожидание хоста после запуска лаунчера
_STRATA_LOAD_TIMEOUT_S = 600.0       # job загрузки модели (55 ГБ — минуты)
# Модель появляется в /v1/models после job done: крупные модели грузятся в
# память 2–3 минуты (qwen3.8-flash-next-iq3_s ~55 ГБ), поэтому ждём щедрые
# 300 с — раньше (120 с) таймаут обрывался, хотя модель успешно догружалась.
_STRATA_SERVED_WAIT_S = 300.0


def _strata_origin(base_url: str) -> str:
    """Origin (scheme://host:port) из baseUrl: API Node-хоста живёт в корне
    сервера, НЕ под /v1 (normalize_base_url добавляет /v1)."""
    parsed = urlparse(normalize_base_url(base_url))
    return f"{parsed.scheme}://{parsed.netloc}"


async def _strata_host_up(origin: str) -> bool:
    """Отвечает ли Node host Strata: любой HTTP-ответ на /api/health (даже
    4xx/5xx) означает, что порт 47831 слушает."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
            await client.get(f"{origin}/api/health")
        return True
    except httpx.HTTPError:
        return False


async def _ensure_strata_host(origin: str) -> bool:
    """Хост жив: если порт не слушает — автозапуск strata-desktop.exe (GUI,
    без окна консоли) и ожидание /api/health до 60 с. True — хост поднялся,
    False — не дождались за отведённое время."""
    if await _strata_host_up(origin):
        return True
    if not STRATA_EXE.is_file():
        raise LLMError(
            f"Хост Strata (порт {STRATA_PORT}) не запущен, и strata-desktop.exe "
            f"не найден: {STRATA_EXE}",
            503,
        )
    try:
        subprocess.Popen(
            [str(STRATA_EXE)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        raise LLMError(f"Не удалось запустить Strata ({STRATA_EXE}): {exc}", 500) from exc
    deadline = time.monotonic() + _STRATA_HOST_START_TIMEOUT_S
    while True:
        if await _strata_host_up(origin):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(1.0)


def _strata_engine_running(base_url: str) -> bool:
    """Существует ли движок Strata: слушает порт 47831 ИЛИ жив процесс
    strata-desktop.exe. Нужно, чтобы кнопка «Выгрузить» оставалась
    разблокированной, пока движок работает, даже если /v1/models ещё пуст
    (модель догружается в память, инстанс не ready). Синхронно (socket +
    tasklist) — снаружи оборачивать run_in_threadpool."""
    port = _url_port(base_url) or STRATA_PORT
    return _port_listening(port) or _tasklist_running(STRATA_PROCESS_NAME)


def _strata_error_text(response: httpx.Response) -> str:
    """Текст ошибки хоста из ответа ({error: "<сообщение>"}) или fallback."""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        message = str(payload.get("error") or "").strip()
        if message:
            return message[:300]
    return f"Хост Strata ответил кодом {response.status_code}"


async def _strata_native_state(origin: str) -> dict[str, Any]:
    """GET {origin}/api/native — состояние хоста (instances, jobs, installed).
    Ошибку хоста (4xx/5xx) прокидываем как LLMError с её статусом."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
            response = await client.get(f"{origin}/api/native")
    except httpx.HTTPError as exc:
        raise LLMError(
            f"Хост Strata недоступен ({origin}/api/native): {exc}", 503
        ) from exc
    if response.status_code >= 400:
        raise LLMError(_strata_error_text(response), response.status_code)
    try:
        payload = response.json()
    except ValueError as exc:
        raise LLMError(
            "Хост Strata ответил некорректным JSON на /api/native", 502
        ) from exc
    return payload if isinstance(payload, dict) else {}


# Префикс семейств в полном имени модели — зеркало FAMILY_PREFIX из
# model-ids.mjs хоста Strata: «qwen3.8-flash-next-iq3_s» и «iq3_s» — одна
# модель (sameModelName сравнивает имена без этого префикса).
_STRATA_FAMILY_PREFIX_RE = re.compile(
    r"^(?:qwen3\.8-flash-next|qwen3\.6-35b-a3b|ornith-1\.5-35b-a3b|hy4-flash"
    r"|inkling-2-mini|ling-3\.2-air|qwen4-35b-a3b)-",
    re.IGNORECASE,
)


def _strata_model_key(model_id: str) -> str:
    """Нормализованный ключ модели: casefold без префикса семейства
    («qwen3.8-flash-next-iq3_s» и «iq3_s» → «iq3_s»). Как sameModelName
    на хосте: по ключу stem из /v1/models сопоставляется с model_name диска."""
    return _STRATA_FAMILY_PREFIX_RE.sub(
        "", str(model_id or "").strip().casefold(), count=1
    )


def _strata_ids_match(left: str, right: str) -> bool:
    """Те же ли это модели по id: точное совпадение (без учёта регистра) либо
    совпадение после снятия префикса семейства («...-iq3_s» == «iq3_s»)."""
    left_cf = str(left or "").strip().casefold()
    right_cf = str(right or "").strip().casefold()
    if not left_cf or not right_cf:
        return False
    if left_cf == right_cf:
        return True
    left_key = _strata_model_key(left_cf)
    return bool(left_key) and left_key == _strata_model_key(right_cf)


def _strata_find_stem_on_disk(model_id: str) -> tuple[str, str] | None:
    """(stem, model_name) из дискового конфига strata-*.json, чей stem или
    model_name совпадает с model_id (точно или без префикса семейства),
    иначе None. Синхронно: обёртка run_in_threadpool — снаружи."""
    for config_path in _strata_config_files():
        stem = config_path.name
        if not (stem.startswith("strata-") and stem.endswith(".json")):
            continue
        stem = stem[len("strata-") : -len(".json")]
        name = ""
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                name = str(data.get("model_name") or "").strip()
        except (OSError, ValueError):
            pass
        if _strata_ids_match(model_id, stem) or (
            name and _strata_ids_match(model_id, name)
        ):
            return stem, name
    return None


async def _strata_resolve_model(base_url: str, model_id: str) -> tuple[str, list[str]]:
    """id из каталога LAS (modelId) → (stem конфига, id для ожидания в
    /v1/models). Stem — аргумент load (хост проверяет strata-<stem>.json в
    installed.models). Источники: 1) installed.models живого хоста; 2) конфиги
    strata-*.json на диске (fallback, хост может быть ещё подниматься).
    Сверка — точная или без префикса семейства (sameModelName хоста)."""
    if await _strata_host_up(_strata_origin(base_url)):
        try:
            state = await _strata_native_state(_strata_origin(base_url))
            installed = state.get("installed")
            models = installed.get("models") if isinstance(installed, dict) else None
            for entry in models if isinstance(models, list) else []:
                if not isinstance(entry, dict):
                    continue
                stem = str(entry.get("model") or "").strip()
                name = str(entry.get("model_name") or "").strip()
                if stem and (
                    _strata_ids_match(model_id, stem)
                    or (name and _strata_ids_match(model_id, name))
                ):
                    served = list(dict.fromkeys(item for item in (stem, name, model_id) if item))
                    return stem, served
        except LLMError:
            pass  # хост моргнул между проверкой и запросом — уходим на диск
    found = await run_in_threadpool(_strata_find_stem_on_disk, model_id)
    if found:
        stem, name = found
        served = list(dict.fromkeys(item for item in (stem, name, model_id) if item))
        return stem, served
    raise LLMError(
        f"Модель {model_id} не найдена в каталоге Strata (установленные модели "
        "или конфиги strata-*.json)",
        400,
    )


async def _strata_load_model(base_url: str, model_id: str) -> dict[str, Any]:
    """Загрузка модели в Strata: поднимаем Node host (автозапуск
    strata-desktop.exe, если порт мёртв), маппим id каталога (model_name) в
    stem конфига, шлём POST /api/native/operations {kind:'load'} (хост сам
    выгружает все инстансы) и поллим job в /api/native до 600 с (qwen4
    balanced грузит ~55 ГБ). После done ждём модель в /v1/models до 300 с
    (крупные модели грузятся в память 2–3 минуты), сверяя id нестрого: хост
    может отдать полный id вместо stem конфига и обратно."""
    origin = _strata_origin(base_url)
    if not await _ensure_strata_host(origin):
        raise LLMError(
            f"Хост Strata не поднялся за {_STRATA_HOST_START_TIMEOUT_S:.0f} с "
            f"({origin}/api/health) — запустите strata-desktop.exe вручную",
            504,
        )
    stem, served_ids = await _strata_resolve_model(base_url, model_id)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            response = await client.post(
                f"{origin}/api/native/operations",
                json={"kind": "load", "args": {"model": stem}},
            )
    except httpx.HTTPError as exc:
        raise LLMError(f"Хост Strata недоступен для загрузки: {exc}", 503) from exc
    if response.status_code >= 400:
        # 409 — параллельная операция движка или активные запросы;
        # 400 — «модель не установлена» и прочее.
        raise LLMError(_strata_error_text(response), response.status_code)
    job_id = ""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            job_id = str(payload.get("id") or "")
    except ValueError:
        pass
    deadline = time.monotonic() + _STRATA_LOAD_TIMEOUT_S
    while True:
        state = await _strata_native_state(origin)
        jobs = state.get("jobs")
        candidates = [
            entry
            for entry in (jobs if isinstance(jobs, list) else [])
            if isinstance(entry, dict) and entry.get("kind") == "load"
        ]
        job = None
        if job_id:
            job = next(
                (entry for entry in candidates if entry.get("id") == job_id), None
            )
        if job is None and candidates:
            job = candidates[-1]  # job не нашли по id — берём последний load
        job_state = str((job or {}).get("state") or "")
        if job_state == "done":
            break
        if job_state == "error":
            detail = str((job or {}).get("error") or "неизвестная ошибка").strip()
            raise LLMError(f"Strata: не удалось загрузить {model_id}: {detail[:300]}", 500)
        if time.monotonic() >= deadline:
            raise LLMError(
                f"Strata: загрузка {model_id} не завершилась за "
                f"{_STRATA_LOAD_TIMEOUT_S:.0f} с",
                504,
            )
        await asyncio.sleep(3.0)
    # Хост отвечает 401 на /v1/* без Bearer-ключа (serving.apiKey в store,
    # пресет Strata — «strata-local»): без ключа опрос /v1/models всегда пуст
    # и ожидание загруженной модели обрывалось бы ложным таймаутом.
    api_key = str(load_settings().get("apiKey") or "").strip() or None
    loaded = await _wait_model_in_v1_models(
        base_url,
        served_ids,
        _STRATA_SERVED_WAIT_S,
        match_loose=True,
        api_key=api_key,
    )
    return {"loaded": loaded}


async def _strata_unload_models(base_url: str) -> dict[str, Any]:
    """Выгрузка ВСЕХ инстансов Strata из памяти (фронтенд не передаёт modelId
    при unload): если хост (47831) не поднят, в памяти ничего нет —
    wasRunning=False (автозапуск не нужен). Каждый инстанс —
    POST /api/native/instances/<uuid>/unload; «no longer loaded» (инстанс уже
    пропал) считается успехом; активные запросы модели — ошибка хоста (409),
    её честно сообщаем (unloaded=False)."""
    origin = _strata_origin(base_url)
    if not await _strata_host_up(origin):
        return {"wasRunning": False, "unloaded": True}
    state = await _strata_native_state(origin)
    instances = state.get("instances")
    instance_ids = [
        str(entry.get("id") or "")
        for entry in (instances if isinstance(instances, list) else [])
        if isinstance(entry, dict) and str(entry.get("id") or "")
    ]
    if not instance_ids:
        return {"wasRunning": False, "unloaded": True}
    errors: list[str] = []
    unloaded = 0
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        for instance_id in instance_ids:
            try:
                response = await client.post(
                    f"{origin}/api/native/instances/{instance_id}/unload"
                )
            except httpx.HTTPError as exc:
                errors.append(f"{instance_id}: {exc}")
                continue
            if response.status_code < 400:
                unloaded += 1
                continue
            message = _strata_error_text(response)
            if "no longer loaded" in message.casefold():
                unloaded += 1  # инстанс уже выгружен — цель достигнута
            else:
                errors.append(message)
    if errors and not unloaded:
        raise LLMError("Strata: не удалось выгрузить модели: " + "; ".join(errors)[:300], 409)
    return {"wasRunning": True, "unloaded": not errors}


class ModelLoadBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    modelId: str = ""
    baseUrl: str = ""
    # Подсказка типа движка с фронтенда ("lmstudio" | "basalt" | "strata");
    # если пуста — определяем по порту в baseUrl (1234 → LM Studio,
    # 8080 → Basalt, 47831 → Strata).
    engine: str = ""


class ModelUnloadBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    baseUrl: str = ""
    engine: str = ""


@router.get("/settings/models/catalog")
async def models_catalog(
    base_url: str | None = Query(default=None, alias="baseUrl"),
    engine: str | None = Query(default=None),
    api_key: str | None = Query(default=None, alias="apiKey"),
) -> dict[str, Any]:
    """Единый каталог чат-моделей: ● загруженные в память движка + ○ на диске.
    Read-only (без PIN — как /api/llm/models).

    Bearer-ключ для /v1/models: query-параметр apiKey, иначе ключ из settings
    (пресет Strata — «strata-local»: без ключа хост отвечает 401 на любой /v1/*
    и «в памяти» всегда 0; Basalt/LM Studio заголовок терпят).

    LM Studio: основной источник — внутренний API GET /api/v0/models: все
    модели диска с РЕАЛЬНЫМ состоянием загрузки (state loaded/not-loaded);
    чистый HTTP, не поднимает сервис (в отличие от lms CLI, который при
    выключенном движке сам стартует Bionic — «самовозрождение» процесса).
    Когда движок выключен, каталог отдаётся из последнего снимка v0-кэша
    (data/lms_models_cache.json), все модели помечаются ○. Fallback без v0,
    но с живым сервером — старая схема (/v1/models + lms ls, безопасна при
    работающем сервисе). Basalt: /v1/models + папка. Strata: /v1/models
    (только загруженные инстансы, id = stem конфига) + конфиги strata-*.json
    (model_name) и папка <data_dir>\\Models; stem и полное имя одной модели
    сводятся в одну запись ● по ключу без префикса семейства (sameModelName
    хоста), модели видны со статусом ○ даже при выключенном приложении.
    Не-чат модели (эмбеддинги, whisper, tts, rerank, mmproj) исключаются
    из всех источников."""
    settings = load_settings()
    effective_url = (base_url or str(settings.get("baseUrl") or "")).strip()
    effective_key = (
        api_key if api_key is not None else str(settings.get("apiKey") or "")
    ).strip() or None
    engine_kind = _detect_engine_kind(effective_url, engine or "")
    loaded_items: list[dict[str, Any]] = []
    engine_online = False
    if effective_url:
        try:
            loaded_items = await list_models(effective_url, effective_key)
            engine_online = True
        except LLMError:
            loaded_items = []
    # Движок «работает» даже при пустом /v1/models (модель ещё грузится в
    # память): для Strata это процесс strata-desktop.exe или порт 47831 —
    # по этому флагу фронтенд разблокирует кнопку «Выгрузить».
    engine_running = engine_online
    if not engine_running and engine_kind == "strata" and effective_url:
        engine_running = await run_in_threadpool(_strata_engine_running, effective_url)
    disk_items: list[dict[str, Any]] = []
    disk_error: str | None = None
    if engine_kind == "lmstudio":
        v0_entries = await _lms_v0_models(effective_url) if effective_url else None
        if v0_entries is not None:
            _save_lms_models_cache(v0_entries)
            engine_online = True
            merged = _lms_v0_catalog_entries(v0_entries)
        elif engine_online:
            # Сервер жив, но v0 нет (старая версия LM Studio): lms ls безопасен,
            # пока сервис работает.
            try:
                disk_items = await run_in_threadpool(_lms_ls_disk_models)
            except LLMError as exc:
                disk_error = exc.message
            merged = _merge_model_catalog(loaded_items, disk_items)
        else:
            # Движок выключен: lms CLI ЗАПРЕЩЁН (самовозрождение Bionic),
            # отдаём кэш — все модели ○ (на диске).
            merged = _lms_v0_catalog_entries(
                _load_lms_models_cache(), force_unloaded=True
            )
            if not merged:
                disk_error = (
                    "движок выключен, кэш дисковых моделей пуст — запустите "
                    "движок и обновите каталог"
                )
    elif engine_kind == "basalt":
        disk_items = await run_in_threadpool(_basalt_disk_models)
        merged = _merge_model_catalog(loaded_items, disk_items)
    elif engine_kind == "strata":
        # Диск читается всегда (при выключенном Strata /v1/models пуст —
        # все модели выйдут ○ «на диске»). /v1/models отдаёт stem конфига,
        # диск — полное model_name: сводим по ключу без префикса семейства,
        # иначе одна модель удваивалась бы (● iq3_s + ○ qwen3.8-...-iq3_s).
        disk_items = await run_in_threadpool(_strata_disk_models)
        merged = _strata_merge_catalog(loaded_items, disk_items)
    else:
        merged = _merge_model_catalog(loaded_items, [])
    return {
        "engine": engine_kind or None,
        "baseUrl": effective_url,
        "engineOnline": engine_online,
        "engineRunning": engine_running,
        "models": merged,
        "loadedCount": sum(1 for item in merged if item["loaded"]),
        "count": len(merged),
        "diskError": disk_error,
    }


@router.post("/settings/models/load")
async def models_load(payload: ModelLoadBody, request: Request) -> dict[str, Any]:
    """Ручная загрузка модели в память движка. LM Studio: убедиться, что
    сервер запущен (иначе lms server start), выгрузить всё (lms unload --all),
    загрузить выбранную (lms load <id> --yes) и дождаться модели в /v1/models.
    Basalt: добить старый basalt.exe и запустить лаунчер (uncensored/
    Abliterated → start_basalt_uncensored.bat, иначе start_basalt.bat),
    ждать до 240 с. Strata: поднять Node host (автозапуск strata-desktop.exe,
    если порт 47831 мёртв), POST /api/native/operations {kind:'load'} и
    поллить job до 600 с, затем ждать модель в /v1/models. Под PIN-защитой
    (401 PIN_REQUIRED без входа)."""
    _require_engine_auth(request)
    model_id = _sanitize_model_id(payload.modelId)
    settings = load_settings()
    base_url = (payload.baseUrl or str(settings.get("baseUrl") or "")).strip()
    if not base_url:
        raise HTTPException(400, "Не задан Base URL движка")
    try:
        base_url = normalize_base_url(base_url)
    except LLMError as exc:
        raise HTTPException(400, str(exc)) from exc
    engine_kind = _detect_engine_kind(base_url, payload.engine or "")
    if not engine_kind:
        raise HTTPException(
            400,
            "Неизвестный тип движка: укажите engine пресета (lmstudio/basalt/strata) "
            "или порт 1234 (LM Studio) / 8080 (Basalt) / 47831 (Strata)",
        )
    try:
        if engine_kind == "lmstudio":
            outcome = await _lmstudio_load_model(base_url, model_id)
        elif engine_kind == "strata":
            outcome = await _strata_load_model(base_url, model_id)
        else:
            outcome = await _basalt_load_model(base_url, model_id)
    except LLMError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    return {"ok": True, "engine": engine_kind, "modelId": model_id, **outcome}


@router.post("/settings/models/unload")
async def models_unload(payload: ModelUnloadBody, request: Request) -> dict[str, Any]:
    """Ручная выгрузка моделей из памяти движка. LM Studio: «lms unload
    --all» — GUI остаётся открытым. Basalt: остановка basalt.exe (taskkill
    /F /T /IM + ожидание исчезновения процесса). Strata: выгрузка ВСЕХ
    инстансов (POST /api/native/instances/<uuid>/unload); если хост (47831)
    выключен, в памяти ничего нет. Под PIN-защитой."""
    _require_engine_auth(request)
    settings = load_settings()
    base_url = (payload.baseUrl or str(settings.get("baseUrl") or "")).strip()
    if not base_url:
        raise HTTPException(400, "Не задан Base URL движка")
    try:
        base_url = normalize_base_url(base_url)
    except LLMError as exc:
        raise HTTPException(400, str(exc)) from exc
    engine_kind = _detect_engine_kind(base_url, payload.engine or "")
    if not engine_kind:
        raise HTTPException(
            400,
            "Неизвестный тип движка: укажите engine пресета (lmstudio/basalt/strata) "
            "или порт 1234 (LM Studio) / 8080 (Basalt) / 47831 (Strata)",
        )
    if engine_kind == "strata":
        try:
            outcome = await _strata_unload_models(base_url)
        except LLMError as exc:
            raise HTTPException(exc.status_code, exc.message) from exc
        return {"ok": True, "engine": "strata", **outcome}
    if engine_kind == "lmstudio":
        if not await _probe_models_endpoint(base_url):
            # Движок выключен: lms CLI сам поднял бы сервис (Bionic
            # «воскрешается»), а выгружать из памяти нечего.
            return {
                "ok": True,
                "engine": "lmstudio",
                "wasRunning": False,
                "unloaded": True,
            }
        try:
            await run_in_threadpool(_lms_cli, ["unload", "--all"], 30.0)
        except LLMError as exc:
            raise HTTPException(exc.status_code, exc.message) from exc
        return {"ok": True, "engine": "lmstudio", "wasRunning": True, "unloaded": True}
    status = await run_in_threadpool(_engine_stop_sequence, "basalt.exe", "", 10.0)
    return {
        "ok": bool(status["stopped"]),
        "engine": "basalt",
        "wasRunning": status["wasRunning"],
        "unloaded": bool(status["stopped"]),
    }


_FOLDER_PICKER_SCRIPT = """
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
try:
    import tkinter as tk
    from tkinter import filedialog
except Exception as exc:
    print("TKINTER_ERROR::" + str(exc))
    raise SystemExit(2)
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
try:
    title = sys.argv[1] if len(sys.argv) > 1 else "Выберите папку"
    path = filedialog.askdirectory(title=title)
finally:
    root.destroy()
print(path or "")
"""


def _open_native_folder_dialog(title: str = "Выберите папку чатов Google AI Studio") -> str:
    """Нативное окно выбора папки (Windows shell через tkinter.filedialog)
    запускается отдельным процессом python: модальный диалог не блокирует
    event loop FastAPI, а сам subprocess выполняется в воркер-потоке.
    Возвращает выбранный путь либо "" (пользователь отменил)."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 600,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", _FOLDER_PICKER_SCRIPT, title], **kwargs
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "Окно выбора папки не дождлось ответа (таймаут 10 минут)") from exc
    except OSError as exc:
        raise HTTPException(500, f"Не удалось открыть окно выбора папки: {exc}") from exc

    stdout = (result.stdout or "").strip()
    if result.returncode == 2 or "TKINTER_ERROR::" in stdout:
        reason = stdout.split("TKINTER_ERROR::", 1)[1].strip() if "TKINTER_ERROR::" in stdout else ""
        if not reason:
            stderr_lines = [line for line in (result.stderr or "").splitlines() if line.strip()]
            reason = stderr_lines[-1][:200] if stderr_lines else "tkinter недоступен"
        raise HTTPException(501, f"Системное окно выбора папки недоступно: {reason[:200]}")
    if result.returncode != 0:
        stderr_lines = [line for line in (result.stderr or "").splitlines() if line.strip()]
        reason = stderr_lines[-1][:200] if stderr_lines else "неизвестная ошибка"
        raise HTTPException(500, f"Не удалось открыть окно выбора папки: {reason}")
    return stdout


@router.post("/system/select-chat-dir")
async def select_chat_dir(path: str | None = None) -> dict[str, Any]:
    """Открывает нативное системное окно выбора папки и переключает CHAT_DIR:
    сохраняет путь в data/settings.json и возвращает новый путь.
    Если ``path`` передан явно (программические сценарии, тесты), диалог
    не открывается — используется он."""
    folder = path.strip() if path and path.strip() else await run_in_threadpool(_open_native_folder_dialog)
    if not folder:
        return {"ok": False, "cancelled": True, "chatDir": str(CHAT_DIR)}
    try:
        resolved = await run_in_threadpool(set_chat_dir, folder)
    except ChatDirError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "ok": True,
        "cancelled": False,
        "chatDir": str(resolved),
        "chatDirExists": resolved.is_dir(),
    }


class WorkspaceBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    dir: str = ""


@router.post("/system/pick-folder")
async def pick_folder(path: str | None = None) -> dict[str, Any]:
    """Нативное окно выбора произвольной папки ПК (Шаг 8.1). Путь при этом
    никуда не сохраняется — его использует вызывающий (привязка чата).
    Если ``path`` передан явно (тесты), диалог не открывается."""
    folder = path.strip() if path and path.strip() else await run_in_threadpool(
        lambda: _open_native_folder_dialog("Выберите рабочую папку для Python")
    )
    if not folder:
        return {"ok": False, "cancelled": True, "folder": ""}
    try:
        resolved = Path(folder).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(400, f"Некорректный путь к папке: {exc}") from exc
    if not resolved.is_dir():
        raise HTTPException(400, f"Папка не существует: {resolved}")
    return {"ok": True, "cancelled": False, "folder": str(resolved), "exists": True}


def _workspace_or_404(chat_id: str) -> None:
    """404 для чужих/кривых chat_id — все workspace-роуты чата через это."""
    if _workspace_meta_file(chat_id) is None:
        raise HTTPException(404, "Чат не найден")


@router.get("/chats/{chat_id}/workspace")
def get_chat_workspace(chat_id: str) -> dict[str, Any] | None:
    """Привязанная рабочая папка чата (или ``null`` — если не привязана)."""
    _workspace_or_404(chat_id)
    return workspace_info(chat_id)


@router.post("/chats/{chat_id}/workspace")
def set_chat_workspace(chat_id: str, payload: WorkspaceBody) -> dict[str, Any]:
    """Привязывает чат к рабочей папке ПК: Python-инструмент будет выполнять
    скрипты прямо в ней, с автоматическими снимками в ``.las_backup``."""
    _workspace_or_404(chat_id)
    try:
        save_workspace_meta(chat_id, payload.dir)
    except WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc
    return workspace_info(chat_id) or {}


@router.delete("/chats/{chat_id}/workspace")
def delete_chat_workspace(chat_id: str) -> dict[str, Any]:
    """Снимает привязку (папка пользователя и её содержимое не трогаются)."""
    _workspace_or_404(chat_id)
    clear_workspace_meta(chat_id)
    return {"ok": True}


@router.post("/chats/{chat_id}/workspace/restore")
async def restore_chat_workspace(chat_id: str) -> dict[str, Any]:
    """Откат содержимого рабочей папки из последнего снимка ``.las_backup``."""
    _workspace_or_404(chat_id)
    workspace = workspace_dir_for(chat_id)
    if workspace is None:
        raise HTTPException(400, "Рабочая папка не привязана или недоступна.")
    try:
        backup_name, restored = await run_in_threadpool(restore_workspace_backup, workspace)
    except WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "restored": restored, "backup": backup_name}


@router.get("/system/presets")
def system_presets() -> dict[str, Any]:
    """Библиотека сохранённых пресетов System Instructions."""
    return {"presets": load_presets()}


@router.post("/system/presets")
def save_system_preset(payload: SystemPresetBody) -> dict[str, Any]:
    """Создание (id пустой/новый) или обновление (существующий id) пресета."""
    title = (payload.title or "").strip()
    if not title:
        raise HTTPException(400, "Укажите название пресета")
    preset, presets = save_preset(payload.id, title, payload.text)
    return {"preset": preset, "presets": presets}


@router.delete("/system/presets/{preset_id}")
def delete_system_preset(preset_id: str) -> dict[str, Any]:
    deleted, presets = delete_preset(preset_id)
    if not deleted:
        raise HTTPException(404, "Пресет не найден")
    return {"ok": True, "deletedId": preset_id, "presets": presets}


@router.post("/system/presets/import-from-chats")
async def import_system_presets() -> dict[str, Any]:
    """Сканирует папку чатов (только чтение) и добавляет отсутствующие по
    тексту системные инструкции в библиотеку пресетов."""
    added, presets = await run_in_threadpool(import_presets_from_chats)
    return {
        "ok": True,
        "added": added,
        "presets": presets,
        "chatDir": str(CHAT_DIR),
    }


# ─── Синхронизация провайдера в конфиги opencode (проект + глобальный) ──────


class OpenCodeSyncBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    baseUrl: str = ""
    apiKey: str | None = None
    model: str = ""
    providerId: str | None = None
    providerName: str | None = None
    # Флаг «Сделать моделью по умолчанию» (чекбокс в UI): true — менять ещё
    # и корневой "model" в конфиге; false (по умолчанию) — только добавлять
    # модель в provider.<id>.models, корневую модель не трогать.
    setDefaultModel: bool = False


OPENCODE_GLOBAL_CONFIG = Path.home() / ".config" / "opencode" / "opencode.json"


def _norm_provider_url(value: str) -> str:
    """Сравнение URL провайдера: localhost и 127.0.0.1 — один адрес,
    хвостовые слеши не важны."""
    return (
        str(value or "")
        .strip()
        .rstrip("/")
        .lower()
        .replace("//127.0.0.1", "//localhost")
    )


def _provider_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return slug or "local"


def _opencode_model_entry(model: str) -> dict[str, Any]:
    """Полный шаблон НОВОЙ записи модели в opencode.json: tool calling,
    reasoning-варианты, мультимодальный ввод и лимиты токенов. Применяется
    только когда модели ещё нет в ``provider.<id>.models`` — существующую
    запись пользователя (включая её ручные variants/limit) не трогаем."""
    return {
        "name": model,
        "tool_call": True,
        "reasoning": True,
        "modalities": {"input": ["text", "image"], "output": ["text"]},
        "limit": {"context": 131072, "output": 32768},
        "variants": {
            "off": {"reasoning_effort": "none"},
            "low": {"reasoning_effort": "low"},
            "high": {"reasoning_effort": "high"},
            "xhigh": {"reasoning_effort": "xhigh"},
        },
    }


def _patch_opencode_config(
    path: Path, base_url: str, api_key: str | None, model: str,
    provider_id: str | None, provider_name: str | None,
    set_default_model: bool = False,
) -> dict[str, Any] | None:
    """Точечно патчит ОДИН провайдер в конфиге opencode (умная синхронизация):
    - все существующие провайдеры (basalt, lmstudio, strata, …) сохраняются;
    - запись УЖЕ существующей модели не перезаписывается — ручные variants/
      limit/name пользователя остаются нетронутыми;
    - обновляется baseURL провайдера, когда он реально отличается;apiKey —
      только если ключ передан;
    - корневой "model" меняется ТОЛЬКО при set_default_model=True (чекбокс
      «Сделать моделью по умолчанию»); иначе его не трогаем;
    - новой модели нет — добавляется полный шаблон (_opencode_model_entry);
    - новому провайдеру выдаётся npm/@ai-sdk/openai-compatible + options.
    ``None`` — файла нет."""
    if not path.is_file():
        return None
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise HTTPException(400, f"Не удалось прочитать {path}: {exc}") from exc
    # Файлы opencode могут жить с UTF-8 BOM — сохраняем исходную кодировку.
    had_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    try:
        raw = json.loads(raw_bytes.decode("utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise HTTPException(400, f"Не удалось прочитать {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise HTTPException(400, f"Конфиг {path} не является JSON-объектом")

    # В конфигах используется единственное число "provider"; "providers" — на всякий.
    providers_key = "provider" if isinstance(raw.get("provider"), dict) else "providers"
    providers = raw.get(providers_key)
    if not isinstance(providers, dict):
        providers = {}
        raw[providers_key] = providers

    # Совпадение провайдера: сначала по ключу (providerId/providerName —
    # «basalt», «lmstudio», «strata»… из пресета LAS), затем по нормализованному
    # baseURL. Так ручной провайдер с известным именем переиспользуется, а не
    # плодится дубликат вида «lmstudio-2».
    norm_target = _norm_provider_url(base_url)
    wanted_keys = {
        str(value).strip().lower()
        for value in (provider_id, provider_name)
        if str(value or "").strip()
    }
    matched_id: str | None = None
    for pid, provider in providers.items():
        if isinstance(provider, dict) and str(pid).strip().lower() in wanted_keys:
            matched_id = str(pid)
            break
    if matched_id is None:
        for pid, provider in providers.items():
            if not isinstance(provider, dict):
                continue
            options = provider.get("options")
            if not isinstance(options, dict):
                continue
            if _norm_provider_url(str(options.get("baseURL") or "")) == norm_target:
                matched_id = str(pid)
                break

    created = False
    if matched_id is None:
        # Провайдера с таким baseURL нет — создаём новый (slug из имени/ID/URL).
        base_slug = _provider_slug(provider_id or provider_name or urlparse(base_url).netloc)
        candidate = base_slug
        suffix = 2
        while candidate in providers:
            existing = providers.get(candidate)
            existing_url = (
                _norm_provider_url(str((existing or {}).get("options", {}).get("baseURL") or ""))
                if isinstance(existing, dict)
                else ""
            )
            if existing_url == norm_target:
                # Тот же URL уже встречается — такой ветки быть не должно
                # (совпадение отфильтровано поиском выше), но страхуемся.
                candidate = None
                break
            candidate = f"{base_slug}-{suffix}"
            suffix += 1
        if candidate is None:
            raise HTTPException(500, f"Не удалось подобрать ключ провайдера в {path}")
        matched_id = candidate
        provider = {
            "npm": "@ai-sdk/openai-compatible",
            "name": (provider_name or provider_id or matched_id).strip(),
            "options": {"baseURL": base_url.strip(), "timeout": False},
            "models": {},
        }
        if api_key:
            provider["options"]["apiKey"] = api_key.strip()
        providers[matched_id] = provider
        created = True
    else:
        provider = providers[matched_id]
        options = provider.get("options")
        if not isinstance(options, dict):
            options = {}
            provider["options"] = options
        # baseURL трогаем только если адрес реально отличается: совпадение по
        # URL уже отфильтровано, а эквивалентные localhost/127.0.0.1 — тем более.
        if _norm_provider_url(str(options.get("baseURL") or "")) != norm_target:
            options["baseURL"] = base_url.strip()
        if api_key:
            options["apiKey"] = api_key.strip()
        # Остальные поля (timeout, name, …) существующего конфига не ломаем.

    models = provider.get("models")
    if not isinstance(models, dict):
        models = {}
        provider["models"] = models
    model_added = False
    if model and model not in models:
        # Новой модели нет — полный шаблон возможностей (reasoning,
        # мультимодальность, лимиты). Существующую запись НЕ перезаписываем.
        models[model] = _opencode_model_entry(model)
        model_added = True
    # Корневой "model" трогаем ТОЛЬКО по флагу «Сделать моделью по умолчанию»:
    # иначе синхронизация лишь добавляет модель в provider.<id>.models, а
    # выбранная по умолчанию модель пользователя остаётся прежней.
    default_model_changed = False
    if model and set_default_model:
        target_model = f"{matched_id}/{model}"
        if raw.get("model") != target_model:
            raw["model"] = target_model
            default_model_changed = True

    atomic_write_json(path, raw)
    if had_bom:
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    return {
        "path": str(path),
        "provider": matched_id,
        "model": model or raw.get("model") or "",
        "created": created,
        "modelAdded": model_added,
        "defaultModelChanged": default_model_changed,
    }


@router.post("/system/opencode-sync")
def opencode_sync(payload: OpenCodeSyncBody, request: Request) -> dict[str, Any]:
    """Синхронизирует активный Base URL / ключ / модель в opencode.json проекта
    и глобальный %USERPROFILE%\\.config\\opencode\\opencode.json. Только локальный
    ПК / доверенное устройство. Остальные провайдеры в конфигах не меняются.
    Корневой "model" обновляется только при payload.setDefaultModel=true."""
    _require_trusted(request)
    base_url = (payload.baseUrl or "").strip()
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(400, "Base URL должен начинаться с http:// или https://")
    model = (payload.model or "").strip()
    api_key = (payload.apiKey or "").strip() or None

    targets = [PROJECT_ROOT / "opencode.json", OPENCODE_GLOBAL_CONFIG]
    patched: list[dict[str, Any]] = []
    skipped: list[str] = []
    for path in targets:
        # Роут синхронный — FastAPI сам исполняет его в пуле воркеров,
        # блочный файловый ввод-вывод event loop не блокирует.
        result = _patch_opencode_config(
            path, base_url, api_key, model,
            payload.providerId, payload.providerName,
            payload.setDefaultModel,
        )
        if result is None:
            skipped.append(str(path))
        else:
            patched.append(result)
    if not patched:
        raise HTTPException(404, "Конфиги opencode.json не найдены (проект и глобальный)")
    return {"ok": True, "patched": patched, "skipped": skipped}


@router.post("/tokens/count")
async def token_count(payload: TokenCountRequest) -> dict[str, Any]:
    attachment_text_tokens = 0
    embedded_text_files = 0
    url_tokens = 0
    url_items: list[dict[str, Any]] = []
    youtube_tokens = 0
    youtube_items: list[dict[str, Any]] = []
    frame_tokens = 0
    frame_items: list[dict[str, Any]] = []
    raw_chat: dict[str, Any] | None = None

    if payload.chatId:
        try:
            raw = await run_in_threadpool(gas_store.load_raw, payload.chatId)
        except (HTTPException, InvalidNameError, FileNotFoundError):
            raw = None
        if isinstance(raw, dict):
            raw_chat = raw
            chunks = raw.get("chunkedPrompt", {}).get("chunks") or []
            for index, chunk in enumerate(chunks):
                if not isinstance(chunk, dict):
                    continue
                for slot in ("inlineFile", "driveDocument"):
                    if not isinstance(chunk.get(slot), dict):
                        continue
                    attachment = get_attachment_bytes(raw, index, slot)
                    if not attachment:
                        continue
                    raw_bytes, mime, name = attachment
                    text: str | None = None
                    if is_docx_attachment(name, mime, raw_bytes):
                        try:
                            text = await run_in_threadpool(docx_bytes_to_markdown, raw_bytes)
                        except Exception:
                            text = None
                    elif is_text_attachment(name, mime):
                        try:
                            text = raw_bytes.decode("utf-8", errors="replace")
                        except OSError:
                            text = None
                    if text:
                        if len(text) > MAX_TEXT_ATTACHMENT_CHARS:
                            text = text[:MAX_TEXT_ATTACHMENT_CHARS]
                        attachment_text_tokens += count_tokens(text)
                        embedded_text_files += 1

            if payload.urlContext:
                chat_name = chat_id_decode(payload.chatId) if payload.chatId else None
                if chat_name:
                    try:
                        records = await run_in_threadpool(
                            gather_url_context, raw, chat_name
                        )
                    except Exception:
                        records = []
                    for record in records:
                        text = str(record.get("text") or "")
                        tokens = count_tokens(text)
                        url_tokens += tokens
                        url_items.append(
                            {
                                "url": record.get("url"),
                                "title": record.get("title"),
                                "tokens": tokens,
                            }
                        )

            # YouTube-транскрипты: только уже загруженный кэш (сетевых запросов нет)
            try:
                yt_records = gather_youtube_context(raw)
            except Exception:
                yt_records = []
            for record in yt_records:
                tokens = count_tokens(str(record.get("text") or ""))
                youtube_tokens += tokens
                youtube_items.append(
                    {
                        "videoId": record.get("videoId"),
                        "url": record.get("url"),
                        "title": record.get("title"),
                        "tokens": tokens,
                    }
                )

            # Кэшированные кадры этих видео (умная нарезка/вырезка): тот же лимит,
            # что и при генерации (gather_video_frames), ~260 токенов на кадр.
            try:
                frame_groups = gather_video_frames(
                    [str(record.get("videoId") or "") for record in yt_records]
                )
            except Exception:
                frame_groups = []
            for group in frame_groups:
                for frame in group["frames"]:
                    tokens = int(frame.get("tokens") or FRAME_TOKEN_ESTIMATE)
                    frame_tokens += tokens
                    frame_items.append(
                        {
                            "videoId": group.get("videoId"),
                            "frameId": frame.get("id"),
                            "timecode": frame.get("timecode"),
                            "source": frame.get("source"),
                            "tokens": tokens,
                        }
                    )

    result = count_request(
        texts=payload.texts,
        system=payload.system,
        image_count=payload.imageCount,
        file_count=max(0, payload.fileCount - embedded_text_files),
        thought_texts=payload.thoughtTexts,
        attachment_text_tokens=attachment_text_tokens,
        url_tokens=url_tokens,
        urls=url_items,
        youtube_tokens=youtube_tokens,
        youtube_items=youtube_items,
        frame_tokens=frame_tokens,
        frame_items=frame_items,
    )

    # Шаг 6.1А-2: раздельный подсчёт — весь архив чата на диске против того,
    # что реально уйдёт в модель с учётом сжатия <session_summary> или
    # защитного среза середины (история > 85K токенов без сжатия).
    compaction: dict[str, Any] | None = None
    if isinstance(raw_chat, dict) and payload.chatId:
        try:
            compaction = await run_in_threadpool(
                compaction_service.get_compaction, payload.chatId
            )
        except Exception:
            compaction = None
    if isinstance(raw_chat, dict):
        plan = plan_chat_context(raw_chat, compaction)
        result["archiveTokens"] = int(plan["archiveTokens"])
        result["activeTokens"] = int(plan["activeTokens"])
        result["isCompacted"] = bool(plan["isCompacted"])
        result["pinnedCount"] = int(plan["pinnedCount"])
        result["compactionMode"] = str(plan["mode"])
        result["savedTokens"] = int(plan["savedTokens"])
    else:
        result["archiveTokens"] = int(result["total"])
        result["activeTokens"] = int(result["total"])
        result["isCompacted"] = False
        result["pinnedCount"] = 0
        result["compactionMode"] = "full"
        result["savedTokens"] = 0
    return result


# ─── Голосовой ввод (VoiceInput): статус, автозапуск, перехват диктовки ─────
# VoiceInput — системная push-to-talk утилита в ~/Documents/VoiceInput (файлы
# чужого проекта: LAS их НЕ изменяет — только запускает voice.bat и читает
# системный буфер обмена). Механика: по горячей клавише (Right Alt) утилита
# пишет микрофон, распознаёт речь Whisper и вставляет текст в активное окно
# через буфер обмена (pyperclip.copy + Ctrl+V). Поэтому LAS ловит диктовку
# опросом буфера (GET /api/voice/clipboard) — это работает даже тогда, когда
# вкладка браузера с LAS не в фокусе.

VOICE_DIR = Path.home() / "Documents" / "VoiceInput"
VOICE_BAT = VOICE_DIR / "voice.bat"

# Запущенный VoiceInput — процесс python.exe/pythonw.exe с VoiceInput\voice.py
# в командной строке (psutil в зависимостях бэкенда нет — спрашиваем Win32).
_VOICE_PS_FILTER = "Name='python.exe' OR Name='pythonw.exe'"
_VOICE_PS_MATCH = r"VoiceInput[\\/]voice\.py"


def _voice_process_running(timeout_s: float = 0.0) -> bool:
    """Запущен ли VoiceInput: python-процесс с voice.py в командной строке.

    Опрос внутри ОДНОГО вызова PowerShell (CIM-запрос + фильтр по командной
    строке, пауза 250 мс между попытками): дёргать CIM на каждую итерацию из
    Python слишком дорого. timeout_s = 0 — одиночная проверка (статус);
    3.0 — ожидание старта процесса после запуска voice.bat."""
    if os.name != "nt":
        return False
    script = (
        "$deadline = (Get-Date).AddSeconds("
        f"{timeout_s:g}"
        ");"
        "while ($true) {"
        f'  $p = Get-CimInstance Win32_Process -Filter "{_VOICE_PS_FILTER}" |'
        f" Where-Object {{ $_.CommandLine -match '{_VOICE_PS_MATCH}' }} |"
        " Select-Object -First 1;"
        " if ($p) { exit 0 };"
        " if ((Get-Date) -ge $deadline) { exit 1 };"
        " Start-Sleep -Milliseconds 250"
        "}"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            timeout=timeout_s + 10.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _spawn_voice_minimized() -> None:
    """Запускает voice.bat в НОВОМ, но СВЁРНУТОМ окне: CREATE_NEW_CONSOLE +
    STARTF_USESHOWWINDOW c SW_SHOWMINNOACTIVE (7) — окно не крадёт фокус у
    браузера и не выпрыгивает перед пользователем; процесс переживает и
    закрытие LAS, и перезапуск сервера (как _spawn_engine_console, но
    минимизировано). stdout/stderr не перенаправляем: живой лог диктовки —
    прямо в это свёрнутое окно."""
    if not VOICE_BAT.is_file():
        raise HTTPException(404, f"Не найден {VOICE_BAT} — VoiceInput не установлен")
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 7  # SW_SHOWMINNOACTIVE
    try:
        subprocess.Popen(
            ["cmd.exe", "/c", str(VOICE_BAT)],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            startupinfo=startup,
            close_fds=True,
        )
    except OSError as exc:
        raise HTTPException(500, f"Не удалось запустить VoiceInput: {exc}") from exc


def _clipboard_text_ctypes() -> str | None:
    """Текст из буфера обмена Windows через Win32 API (ctypes):
    OpenClipboard → GetClipboardData(CF_UNICODETEXT=13) → GlobalLock →
    c_wchar_p. Буфер может быть временно занят другим приложением — до 5
    попыток с паузой 50 мс. None — буфер так и не открылся; "" — текста нет."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    # Типы обязательны: по умолчанию restype — c_int, который на 64-битном
    # Python обрезает 64-битный HANDLE до 32 бит (GlobalLock получил бы
    # мусорный указатель).
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    for _ in range(5):
        if not user32.OpenClipboard(None):
            time.sleep(0.05)
            continue
        try:
            handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
            if not handle:
                return ""
            pointer = kernel32.GlobalLock(handle)
            if not pointer:
                return ""
            try:
                return ctypes.c_wchar_p(pointer).value or ""
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    return None


def _clipboard_text_powershell() -> str | None:
    """Запасной путь чтения буфера: PowerShell Get-Clipboard (UTF-8).
    None — команда не отработала; "" — в буфере нет текста. Хвостовые переводы
    строк срезаем: их добавляет сам рендер вывода PowerShell, а ctypes-путь
    их не несёт — оба пути должны давать идентичный результат."""
    script = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8;"
        "$ErrorActionPreference = 'Stop';"
        "try { Get-Clipboard -Raw } catch { exit 1 }"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return (result.stdout or "").rstrip("\r\n")


def _read_clipboard_text() -> str | None:
    """Текст системного буфера обмена: сначала Win32/ctypes (быстро, без
    запуска PowerShell), при неудаче — Get-Clipboard. None — прочитать не
    удалось (эндпоинт ответит 503, фронтенд продолжит опрос)."""
    text = _clipboard_text_ctypes()
    if text is not None:
        return text
    return _clipboard_text_powershell()


@router.get("/voice/status")
async def voice_status() -> dict[str, Any]:
    """Запущен ли VoiceInput (python-процесс с voice.py в командной строке)."""
    running = await run_in_threadpool(_voice_process_running, 0.0)
    return {"running": running}


@router.post("/voice/ensure")
async def voice_ensure() -> dict[str, Any]:
    """Гарантирует запуск VoiceInput перед диктовкой: если процесс не найден —
    стартует voice.bat в свёрнутом окне и ждёт появления python-процесса до 3
    секунд. justStarted=true — процесс только что подняли (фронтенду нужно
    время на загрузку модели Whisper в VRAM). Подтверждение процесса внутри 3
    секунд не обязательно: первый запуск может создавать .venv и ставить
    зависимости минутами — фронтенд в любом случае переходит в режим
    ожидания диктовки."""
    if await run_in_threadpool(_voice_process_running, 0.0):
        return {"running": True, "justStarted": False}
    await run_in_threadpool(_spawn_voice_minimized)
    running = await run_in_threadpool(_voice_process_running, 3.0)
    return {"running": running, "justStarted": True}


@router.get("/voice/clipboard")
async def voice_clipboard() -> dict[str, Any]:
    """Текущий текст системного буфера обмена Windows. Диктовка VoiceInput
    проходит через буфер (pyperclip.copy + Ctrl+V), поэтому опрос этого
    эндпоинта ловит её даже при неактивной вкладке браузера. 503 — буфер не
    прочитан (занят другим приложением): фронтенд продолжит опрос."""
    text = await run_in_threadpool(_read_clipboard_text)
    if text is None:
        raise HTTPException(503, "Буфер обмена недоступен")
    return {"text": text}
