"""System, settings and token endpoints."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .. import compaction_service, gas_store
from ..attachments import get_attachment_bytes, is_docx_attachment, is_text_attachment
from ..config import (
    CHAT_DIR,
    PROJECT_ROOT,
    ChatDirError,
    DEFAULT_HARNESS_CUSTOM_CMD,
    DEFAULT_HARNESS_PRESET,
    HARNESS_PRESETS,
    SEARCH_MODES,
    SEARCH_PROVIDERS,
    normalize_thinking_level,
    public_settings,
    load_settings,
    save_settings,
    set_chat_dir,
)
from .auth import auth_state
from ..docx import docx_bytes_to_markdown
from ..llm import LLMError, MAX_TEXT_ATTACHMENT_CHARS, normalize_base_url, normalize_verbosity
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
    searchProvider: str | None = None
    searxngUrl: str | None = None
    braveApiKey: str | None = None
    tavilyApiKey: str | None = None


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
        raise HTTPException(400, "Поисковый провайдер: ddgs | searxng | brave | tavily")
    mode = str(changed.get("searchMode") or "").strip().lower()
    if changed.get("searchMode") is not None and mode and mode not in SEARCH_MODES:
        raise HTTPException(400, "Режим поиска: auto | always | deep")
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

    for key in ("model", "reasoningMode", "thinkingLevel", "temperature", "maxOutputTokens", "topP", "sendAttachments", "contextWindow", "urlContext", "searchEnabled", "searchMode", "responseVerbosity", "searchProvider", "searxngUrl"):
        if key in changed and changed[key] is not None:
            current[key] = changed[key]

    current["thinkingLevel"] = normalize_thinking_level(current.get("thinkingLevel"))
    current["responseVerbosity"] = normalize_verbosity(current.get("responseVerbosity"))
    current["reasoningMode"] = current["thinkingLevel"] != "NONE"

    current["temperature"] = min(2.0, max(0.0, float(current.get("temperature", 1.0))))
    current["topP"] = min(1.0, max(0.0, float(current.get("topP", 0.95))))
    current["maxOutputTokens"] = min(262144, max(1, int(current.get("maxOutputTokens", 8192))))
    current["contextWindow"] = min(2_000_000, max(2048, int(current.get("contextWindow", 131072))))

    saved = save_settings(current)
    return {"settings": public_settings(saved), "chatDir": str(CHAT_DIR)}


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


class EngineStopBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    # Мягкая остановка (CLI движка): выполняется ПЕРЕД принудительным
    # taskkill; если пуста или процесс всё ещё висит — добиваем processName.
    stopCommand: str = ""
    processName: str = ""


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
    выполняем stopCommand пресета (мягкая остановка, 10 с), затем если
    processName всё ещё висит (например, обычный Basalt перед Uncensored),
    добиваем его taskkill /F /T /IM; после этого стартуем startCommand в новом
    окне консоли (живые логи tok/s — прямо в это окно) и ждём готовности
    /v1/models (до 25 с)."""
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

    stopped_previous = False
    if process_name or stop_command:
        status = await run_in_threadpool(
            _engine_stop_sequence, process_name, stop_command, 8.0
        )
        stopped_previous = status["wasRunning"] and status["stopped"]
        if process_name and not status["stopped"]:
            raise HTTPException(
                500, f"Не удалось остановить {process_name} перед запуском нового движка"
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
    """Останавливает локальный движок гибко: если в пресете задан stopCommand
    (например, для LM Studio — «lms unload --all»), сначала выполняем его
    (таймаут 10 с) — мягкая выгрузка без убийства GUI; затем если processName
    задан и процесс всё ещё висит, добиваем его taskkill /F /T /IM и
    проверяем по tasklist, что процесс реально исчез (статус освобождения
    ресурсов GPU/память)."""
    _require_engine_auth(request)
    process_name = _sanitize_process_name(payload.processName or "")
    stop_command = (payload.stopCommand or "").strip()
    if not process_name and not stop_command:
        raise HTTPException(
            400,
            "Для пресета не задано ни имя процесса (processName), "
            "ни команда остановки (stopCommand)",
        )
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
