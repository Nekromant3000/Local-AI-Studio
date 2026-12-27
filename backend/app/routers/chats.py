"""Chat CRUD, attachment streaming and generation endpoint."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from urllib.parse import urlsplit

from .. import compaction_service, gas_store, memory_retriever, request_snapshot
from ..attachments import (
    ATTACHMENT_SLOTS,
    get_attachment_bytes,
    hydrate_temp_inline_attachments,
)
from ..compaction_service import CompactionError
from ..config import (
    DEFAULT_HARNESS_PRESET,
    DEFAULT_SEARCH_MODE,
    DEFAULT_SHOP_CITY,
    DEFAULT_SHOP_MODE,
    DEFAULT_SHOP_SCOPE,
    DEFAULT_THINKING_LEVEL,
    GAS_THINKING_BY_LEVEL,
    SEARCH_DEEP_ROUNDS,
    SEARCH_MODES,
    SHOP_MODES,
    SHOP_SCOPES,
    load_settings,
    normalize_thinking_level,
    THINKING_MAX_OUTPUT_TOKENS,
)
from ..python_executor import (
    clear_workspace_meta,
    load_workspace_meta,
    save_workspace_meta,
    workspace_dir_for,
)
from ..harness_runner import (
    HarnessError,
    find_opencode_session,
    kill_process_tree,
    read_harness_sentinel,
    resolve_harness_command,
    stream_harness,
    write_harness_sentinel,
)
from ..llm import (
    DEFAULT_PYTHON_MODE,
    DEFAULT_VERBOSITY,
    LLMError,
    append_to_last_user,
    build_global_memory_block,
    build_grounding_metadata,
    build_local_memory_block,
    build_messages,
    clean_generated_title,
    CleanRussianStreamFilter,
    fallback_title,
    generate_chat_title,
    generate_thread_answer,
    HARNESS_LOG_MAX_LINES,
    insert_near_session_summary,
    iter_completion_with_python,
    iter_search_events,
    make_generated_chunks,
    model_thinking_profile,
    normalize_clean_russian,
    normalize_verbosity,
    prepare_truncation,
    resolve_model_thinking_level,
    _strip_python_blocks,
)
from ..search_service import (
    SearchError,
    build_search_block,
    build_shopping_block,
    strip_trailing_sources,
)
from ..tokens import count_tokens
from .auth import is_local_request, is_trusted_device
from ..url_context import (
    MAX_URLS_PER_CHAT,
    load_cached_url,
    load_chat_meta,
    set_chat_meta_value,
    set_url_excluded,
    urls_in_chat,
)
from ..utils import InvalidNameError, chat_id_decode, utc_now_iso

router = APIRouter(prefix="/api/chats", tags=["chats"])


class ChatCreateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str | None = None
    autoTitle: bool = False


class ChatSaveBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    chat: dict[str, Any]
    baseRevision: str | None = None


class ChatRenameBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str


class LocalApiSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    baseUrl: str = "http://localhost:1234/v1"
    model: str = ""
    reasoningMode: bool = False
    thinkingLevel: str = DEFAULT_THINKING_LEVEL
    temperature: float = 1.0
    maxOutputTokens: int = 8192
    topP: float = 0.95
    sendAttachments: bool = True
    contextWindow: int = 131072
    urlContext: bool = True
    searchEnabled: bool = False
    searchMode: str = DEFAULT_SEARCH_MODE
    # Плотность ответа: concise («по делу», по умолчанию) | brief («1–3 фразы»)
    # | detailed («Подробно»). Хранится в runSettings.localApi JSON чата.
    responseVerbosity: str = DEFAULT_VERBOSITY
    # «Чистый русский» (по умолчанию включён): системная директива бэкенда —
    # без CJK-иероглифов и случайных англицизмов в русских ответах.
    cleanRussian: bool = True
    # «Режим Диагноста» (по умолчанию выключен): системная директива — при
    # описании проблемы/бага/ошибки без ключевых вводных (логи, конфиг,
    # версии, железо, контекст) модель сначала задаёт 2–3 гипотезы и 3–4
    # точных диагностических вопроса (llm.py). Работает и при выключенном
    # Веб-поиске. Запрос принимает и `diagnosticMode`, и `diagnostic_mode`.
    diagnosticMode: bool = Field(
        False, validation_alias=AliasChoices("diagnosticMode", "diagnostic_mode")
    )
    # «Вайб-шопинг» (Этап 2): режим витрины (off | auto | on), фильтр площадок
    # (retail | marketplaces | all) и город/ПВЗ — переопределяются на уровне
    # чата (runSettings.localApi или тело generate); невалидное значение
    # нормализуется к дефолту в _merged_settings.
    vibeShoppingMode: str = DEFAULT_SHOP_MODE
    shopScope: str = DEFAULT_SHOP_SCOPE
    shopCity: str = DEFAULT_SHOP_CITY


class SteerBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str
    # Этап 2: чипс «⚡ Хватит думать, отвечай» — принудительный thinking off
    # для следующего запуска генерации (флаг одноразовый, хранится в чат-мете).
    forceAnswer: bool = False


# Этап 2: детект просьбы «отвечай сразу» в тексте steering-инструкции —
# даже без явного forceAnswer гасим размышления на следующий запуск.
_FORCE_ANSWER_RE = re.compile(
    r"хватит\s+думать|отвечай\s+сразу|отвечай\s+сейчас|просто\s+ответ|"
    r"без\s+размышлени|не\s+нужно\s+думать|сразу\s+ответ|без\s+мыслей",
    re.IGNORECASE,
)

# Компактные управляющие плашки (isSteer): короткая метка для чанка steering.
_STEER_LABEL_MAX = 60

# Системная подсказка хода для чипса «🐍 Проверь через Python»: модель сразу
# вызывает песочницу вместо длинных рассуждений.
_PYTHON_STEER_HINT = (
    "Не пиши длинных рассуждений — сразу вызови <python>...</python> "
    "для проверки вычислений."
)


def _steer_chip_profile(text: str, force_answer: bool) -> tuple[str, dict[str, Any]]:
    """Определяет тип steering-реплики: (короткая метка, обновления чат-меты).

    - «⚡ Хватит думать, отвечай» / «✂️ Короче, без воды» → принудительный
      thinking off для следующего запуска генерации (мгновенный финальный текст);
    - «🐍 Проверь через Python» → thinking low + системная подсказка хода;
    - любая другая инструкция → метка из короткого текста реплики пользователя.
    """
    lowered = text.lower()
    if force_answer or _FORCE_ANSWER_RE.search(text):
        return "Хватит думать, отвечай", {"steerForceNoThinking": True}
    if "короче" in lowered or "без воды" in lowered:
        return "Короче, без воды", {"steerForceNoThinking": True}
    if "python" in lowered or "песочниц" in lowered:
        return (
            "Проверь через Python",
            {"steerForceThinkingLevel": "LOW", "steerHint": _PYTHON_STEER_HINT},
        )
    label = " ".join(text.split())
    if len(label) > _STEER_LABEL_MAX:
        label = label[: _STEER_LABEL_MAX - 1].rstrip() + "…"
    return label, {}


class _ActiveStream:
    """Активная генерация чата для мягкого прерывания («steering», Шаг 9).

    ``cancel`` выставляет POST /api/chats/{id}/steer: цикл SSE в generate()
    замечает флаг на следующем событии потока, сохраняет частичные <think> и
    выполненные Python-шаги в JSON чата и ставит ``partial_done``.
    """

    def __init__(self) -> None:
        self.cancel = False
        self.correction = ""
        self.partial_done = asyncio.Event()
        # Живые буферы накопленного ответа: единый источник правды для цикла SSE
        # и для /thinking-thread (+ /thinking-thread/pause): если отменённый поток
        # ещё не успел сохранить частичный чанк в JSON, эндпоинты материализуют
        # буфер сами вместо ошибки «Пока нечего обсуждать» (фикс гонки).
        self.buffer_reasoning: list[str] = []
        self.buffer_content: list[str] = []
        self.buffer_runs: list[dict[str, Any]] = []
        # Запуски CLI-агента (Харнес): буфер для steered-partial — выполненные
        # шаги харнеса сохраняются в чанк вместе с Python-шагами.
        self.buffer_harness_runs: list[dict[str, Any]] = []
        # Дедупликация <think> при паузе («Обсудить в мыслях»): если pause уже
        # материализовал буфер в чанк модели, steered-ветка стрима не должна
        # перезаписывать ту же мысль вторым чанком (МЫСЛЬ 1 + МЫСЛЬ 2).
        self.pause_done = asyncio.Event()
        self.saved_thinking = ""
        # Мгновенная отмена CLI-агента («Остановить»): generate() кладёт сюда
        # свой harness_cancel_event и PID дерева процессов харнеса, чтобы
        # POST /cancel мог выставить Event и убить процесс taskkill /F /T
        # немедленно — не дожидаясь опроса моста, GC или закрытия сокета.
        self.harness_cancel_event: asyncio.Event | None = None
        self.harness_pid: int | None = None
        # Обнаруженный session_id opencode текущего запуска харнеса (событие
        # harness_session из llm.py): «Вклиниться в агента» продолжает эту
        # сессию вопросом через `opencode run -s <sid>` mid-run/после стопа.
        self.harness_session_id: str | None = None
        # PID дерева процессов steering-запуска (/harness-steer): /cancel
        # убивает его наравне с основным харнесом.
        self.steer_pid: int | None = None


# Реестр активных генераций по chat_id (в памяти процесса).
_ACTIVE_STREAMS: dict[str, _ActiveStream] = {}


class _HarnessWindow:
    """Видимое окно живого лога CLI-агента чата (tail-скрипт ``.ps1``).

    Регистрируется колбэком ``window_callback`` сразу после открытия окна
    (``_stream_with_terminal`` в harness_runner). «⏸ Пауза» и «Завершить»
    пишут состояния сентинеля (``PAUSE:<nonce>``/``STOP:<nonce>``) напрямую в
    ``exit_file`` — окно живёт по своему протоколу состояний: PAUSE печатает
    разделитель и продолжает стримить тот же лог, STOP закрывается сразу."""

    def __init__(self, log_file: Path, exit_file: Path) -> None:
        self.log_file = log_file
        self.exit_file = exit_file
        # True после «⏸ Пауза»: окно открыто, ждём вопроса пользователя;
        # steering дописывает ответ агента в тот же лог (append_log).
        self.paused = False
        # PID дерева процессов steering-запуска этого окна (/harness-steer):
        # /cancel убивает его наравне с основным харнесом.
        self.steer_pid: int | None = None


# Реестр окон живого лога по chat_id (в памяти процесса).
_HARNESS_WINDOWS: dict[str, _HarnessWindow] = {}


def _sentinel_nonce() -> str:
    """Уникальный nonce для состояний сентинеля окна (мс эпохи).

    Каждое состояние уникально: tail-скрипт печатает разделитель паузы только
    при СМЕНЕ значения, поэтому повторный ``PAUSE:<новый nonce>`` после
    steering снова выводит разделитель в окно."""
    return str(int(time.time() * 1000))


class GenerateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    startIndex: int | None = None
    settings: LocalApiSettings | None = None
    # Шаг 6.3: одноразовый (эфемерный) глобальный поиск по памяти других чатов.
    # Флаг НЕ входит в LocalApiSettings — он не сохраняется в JSON чата.
    useGlobalMemory: bool = False
    # Шаг 7.1: режим Python-песочницы (auto|always|off), тоже эфемерный.
    pythonMode: str = DEFAULT_PYTHON_MODE
    # CLI-агент (Харнес): эфемерный флаг «Авто/Выкл» из Composer; работает
    # только на локальном ПК / доверенном устройстве с выбранной рабочей папкой.
    harnessEnabled: bool = False
    # Шаг 4: режим «Инкогнито» — временный чат живёт только в памяти браузера.
    # Флаг НЕ сохраняется: полный документ чата приходит в payload.chat, бэкенд
    # ничего не пишет на диск и отключает подмешивание памяти (RAG/профильные
    # факты). Поиск, Deep Research, Python, Харнес и инспектор работают как
    # обычно.
    incognito: bool = False
    # Полный эфемерный документ чата (incognito-режим): вместо чтения с диска.
    chat: dict[str, Any] | None = None
    # Одноразовые steering-флаги для инкогнито (чат-меты на диске нет): фронтенд
    # возвращает их из ответа POST /steer в следующем generate().
    steerMeta: dict[str, Any] | None = None


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _merged_settings(raw: dict[str, Any], body: GenerateBody | None = None) -> LocalApiSettings:
    global_settings = load_settings()
    values: dict[str, Any] = {
        "baseUrl": global_settings.get("baseUrl") or "http://localhost:1234/v1",
        "model": global_settings.get("model") or "",
        "reasoningMode": bool(global_settings.get("reasoningMode", False)),
        "thinkingLevel": normalize_thinking_level(global_settings.get("thinkingLevel")),
        "temperature": float(global_settings.get("temperature", 1.0)),
        "maxOutputTokens": int(global_settings.get("maxOutputTokens", 8192)),
        "topP": float(global_settings.get("topP", 0.95)),
        "sendAttachments": bool(global_settings.get("sendAttachments", True)),
        "contextWindow": int(global_settings.get("contextWindow", 131072)),
        "urlContext": bool(global_settings.get("urlContext", True)),
        "searchEnabled": bool(global_settings.get("searchEnabled", False)),
        "searchMode": str(global_settings.get("searchMode") or DEFAULT_SEARCH_MODE),
        "responseVerbosity": str(
            global_settings.get("responseVerbosity") or DEFAULT_VERBOSITY
        ),
        "cleanRussian": bool(global_settings.get("cleanRussian", True)),
        "diagnosticMode": bool(global_settings.get("diagnosticMode", False)),
        "vibeShoppingMode": str(
            global_settings.get("vibeShoppingMode") or DEFAULT_SHOP_MODE
        ),
        "shopScope": str(global_settings.get("shopScope") or DEFAULT_SHOP_SCOPE),
        "shopCity": str(global_settings.get("shopCity") or DEFAULT_SHOP_CITY),
    }
    run_settings = raw.get("runSettings") if isinstance(raw.get("runSettings"), dict) else {}
    local = run_settings.get("localApi") if isinstance(run_settings.get("localApi"), dict) else {}
    for key in values:
        if key in local and local[key] is not None:
            values[key] = local[key]
    # Обратная совместимость старых чатов: thinkingLevel в localApi мог отсутствовать.
    if "thinkingLevel" not in local or local.get("thinkingLevel") is None:
        if "reasoningMode" in local and local.get("reasoningMode") is not None:
            values["thinkingLevel"] = "HIGH" if local["reasoningMode"] else "NONE"
        elif run_settings.get("thinkingLevel"):
            values["thinkingLevel"] = normalize_thinking_level(run_settings["thinkingLevel"])
        else:
            values["thinkingLevel"] = global_settings.get("thinkingLevel", DEFAULT_THINKING_LEVEL)
    if body and body.settings:
        sent = body.settings.model_dump(exclude_unset=True)
        for key, value in sent.items():
            values[key] = value
        if "thinkingLevel" not in sent and "reasoningMode" in sent:
            values["thinkingLevel"] = "HIGH" if body.settings.reasoningMode else "NONE"
    values["thinkingLevel"] = normalize_thinking_level(values["thinkingLevel"])
    # reasoningMode остаётся производным флагом «мышление включено» для старых клиентов.
    values["reasoningMode"] = values["thinkingLevel"] != "NONE"
    mode = str(values.get("searchMode") or "").strip().lower()
    values["searchMode"] = mode if mode in SEARCH_MODES else DEFAULT_SEARCH_MODE
    # «Вайб-шопинг» (Этап 2): режим/фильтр площадок — из whitelist (off|auto|on /
    # retail|marketplaces|all), город — непустая строка; мусор → дефолт.
    shop_mode = str(values.get("vibeShoppingMode") or "").strip().lower()
    values["vibeShoppingMode"] = (
        shop_mode if shop_mode in SHOP_MODES else DEFAULT_SHOP_MODE
    )
    shop_scope = str(values.get("shopScope") or "").strip().lower()
    values["shopScope"] = (
        shop_scope if shop_scope in SHOP_SCOPES else DEFAULT_SHOP_SCOPE
    )
    values["shopCity"] = str(values.get("shopCity") or "").strip() or DEFAULT_SHOP_CITY
    values["responseVerbosity"] = normalize_verbosity(values["responseVerbosity"])
    values["temperature"] = min(2.0, max(0.0, float(values["temperature"])))
    values["topP"] = min(1.0, max(0.0, float(values["topP"])))
    values["maxOutputTokens"] = min(262144, max(1, int(values["maxOutputTokens"])))
    values["contextWindow"] = min(2_000_000, max(2048, int(values["contextWindow"])))
    return LocalApiSettings(**values)


@router.get("")
def list_chats(
    q: str | None = None,
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    chats = gas_store.list_chats(q, force=refresh)
    return {
        "chats": chats,
        "total": len(chats),
        "folder": str(gas_store.CHAT_DIR),
    }


@router.post("", status_code=201)
def create_chat(payload: ChatCreateBody) -> dict[str, Any]:
    return gas_store.create_chat(
        payload.title, load_settings(), auto_title=bool(payload.autoTitle)
    )


class PersistChatBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Эфемерный chat_id инкогнито-чата (клиентский, base64url «Incognito <ts>»).
    chatId: str
    chat: dict[str, Any]
    title: str | None = None
    # Инлайн-снапшот инспектора из done-события (если фронт его сохранил).
    snapshot: dict[str, Any] | None = None


_PERSIST_TITLE_MAX = 45


def _first_user_text(chat: dict[str, Any]) -> str:
    """Первое непустое пользовательское сообщение чата (без thought/steer)."""
    chunked = chat.get("chunkedPrompt")
    if not isinstance(chunked, dict):
        return ""
    chunks = chunked.get("chunks")
    if not isinstance(chunks, list):
        return ""
    for chunk in chunks:
        if not isinstance(chunk, dict) or chunk.get("role") != "user":
            continue
        if chunk.get("isThought") or chunk.get("isSteer"):
            continue
        text = str(chunk.get("text") or "").strip()
        if text:
            return text
    return ""


def _short_persist_title(text: str) -> str:
    """Запасное название: первые ~45 символов сообщения, обрез по границе слов."""
    cleaned = re.sub(r"```.*?```", " ", str(text or ""), flags=re.DOTALL)
    cleaned = re.sub(r"[#*_>`~\[\]()!|]+", " ", cleaned)
    cleaned = re.sub(r"https?://\S+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > _PERSIST_TITLE_MAX:
        cut = cleaned[:_PERSIST_TITLE_MAX]
        space = cut.rfind(" ")
        if space >= 15:
            cut = cut[:space]
        cleaned = cut.rstrip(" ,;:!?.—–-")
    return clean_generated_title(cleaned)


@router.post("/persist", status_code=201)
async def persist_temporary_chat(payload: PersistChatBody) -> dict[str, Any]:
    """Шаг 4: «💾 Сохранить в чаты» — запись временного инкогнито-чата в основную БД.

    Одним запросом: создаёт файл обычного чата (заголовок: явный payload.title,
    иначе авто-название как у обычных чатов — модель по первому сообщению, при
    неудаче первые ~45 символов сообщения; «Инкогнито-чат» только если
    пользовательского текста нет вообще), записывает всю переписку
    (сообщения, thinking, источники/медиа, вложения), переносит мету рабочей
    папки с эфемерного id и кладёт инлайн-снапшот инспектора на диск.
    Возвращает сохранённый документ — фронт плавно переводит временный чат
    в обычный."""

    title = str(payload.title or "").strip()
    first_user_text = _first_user_text(payload.chat)
    if not title and first_user_text:
        # Тот же механизм авто-названия, что в generate(): сначала модель
        # (настройки чата → глобальные), при любом сбое — обрез первого сообщения.
        settings = _merged_settings(payload.chat)
        if settings.model.strip():
            try:
                title = await generate_chat_title(
                    base_url=settings.baseUrl,
                    api_key=str(load_settings().get("apiKey") or ""),
                    model=settings.model,
                    user_text=first_user_text,
                )
            except Exception:
                # Название не должно ронять сохранение переписки.
                title = ""
        title = title or _short_persist_title(first_user_text)
    if not title:
        title = "Инкогнито-чат"

    def _persist() -> dict[str, Any]:
        # create_chat ОБЯЗАТЕЛЬНО до save_document: resolve_path требует
        # существующего файла чата.
        doc = gas_store.create_chat(title, load_settings())
        return gas_store.save_document(doc["id"], payload.chat)

    saved = await run_in_threadpool(_persist)

    # Перенос рабочей папки: мета эфемерного id → мета нового чата.
    try:
        ws_meta = load_workspace_meta(payload.chatId)
        folder = str((ws_meta or {}).get("dir") or "").strip()
        if folder:
            save_workspace_meta(saved["id"], folder)
            clear_workspace_meta(payload.chatId)
    except Exception:
        # Привязка папки не должна ломать сохранение переписки.
        pass

    # Инлайн-снапшот инспектора → на диск нового чата.
    snapshot = payload.snapshot if isinstance(payload.snapshot, dict) else None
    if snapshot:
        try:
            await run_in_threadpool(request_snapshot.save_snapshot, saved["title"], snapshot)
        except Exception:
            pass

    return saved


@router.get("/{chat_id}")
def get_chat(chat_id: str) -> dict[str, Any]:
    return gas_store.get_document(chat_id)


@router.put("/{chat_id}")
def save_chat(chat_id: str, payload: ChatSaveBody) -> dict[str, Any]:
    return gas_store.save_document(chat_id, payload.chat)


@router.patch("/{chat_id}")
def rename_chat(chat_id: str, payload: ChatRenameBody) -> dict[str, Any]:
    return gas_store.rename_chat(chat_id, payload.title)


@router.delete("/{chat_id}")
def delete_chat(chat_id: str) -> dict[str, Any]:
    gas_store.delete_chat(chat_id, move_to_trash=True)
    return {"ok": True}


@router.get("/{chat_id}/assets/{chunk_index}/{slot}")
def chat_asset(
    chat_id: str,
    chunk_index: int,
    slot: str,
    download: bool = Query(default=False),
) -> Response:
    if slot not in ATTACHMENT_SLOTS:
        raise HTTPException(404, "Неизвестный тип вложения")
    raw = gas_store.load_raw(chat_id)
    attachment = get_attachment_bytes(raw, chunk_index, slot)
    if attachment is None:
        raise HTTPException(
            404,
            "Вложение недоступно локально. Привяжите файл из папки Google AI Studio.",
        )
    raw_bytes, mime, name = attachment
    from urllib.parse import quote

    disposition = "attachment" if download else "inline"
    headers = {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name)}",
        "Cache-Control": "private, max-age=600",
    }
    return Response(content=raw_bytes, media_type=mime, headers=headers)


class UrlContextBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    urlId: str
    excluded: bool = True


def _chat_name_or_none(chat_id: str) -> str | None:
    try:
        return chat_id_decode(chat_id)
    except InvalidNameError:
        return None


@router.get("/{chat_id}/url-context")
def get_url_context(chat_id: str) -> dict[str, Any]:
    raw = gas_store.load_raw(chat_id)
    chat_name = _chat_name_or_none(chat_id)
    excluded: set[str] = set()
    if chat_name:
        excluded = {str(x) for x in load_chat_meta(chat_name).get("excludedUrlIds") or []}
    items: list[dict[str, Any]] = []
    for item in urls_in_chat(raw)[:MAX_URLS_PER_CHAT]:
        cached = load_cached_url(item["urlId"])
        text = str((cached or {}).get("text") or "")
        items.append(
            {
                "url": item["url"],
                "urlId": item["urlId"],
                "domain": urlsplit(item["url"]).netloc,
                "title": str((cached or {}).get("title") or ""),
                "cached": bool(text),
                "tokens": count_tokens(text) if text else 0,
                "truncated": bool((cached or {}).get("truncated")),
                "excluded": item["urlId"] in excluded,
            }
        )
    return {"items": items}


@router.put("/{chat_id}/url-context")
def put_url_context(chat_id: str, payload: UrlContextBody) -> dict[str, Any]:
    chat_name = _chat_name_or_none(chat_id)
    if not chat_name:
        raise HTTPException(400, "Некорректный id чата")
    url_id_pattern = payload.urlId.strip().lower()
    if len(url_id_pattern) != 40 or any(c not in "0123456789abcdef" for c in url_id_pattern):
        raise HTTPException(400, "Некорректный идентификатор ссылки")
    raw = gas_store.load_raw(chat_id)
    known = {item["urlId"] for item in urls_in_chat(raw)}
    if url_id_pattern not in known:
        raise HTTPException(404, "Ссылка не найдена в чате")
    excluded_ids = set_url_excluded(chat_name, url_id_pattern, bool(payload.excluded))
    return {"ok": True, "excludedUrlIds": sorted(excluded_ids)}


class PinBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    index: int


def _compaction_error(exc: Exception) -> HTTPException:
    return HTTPException(
        getattr(exc, "status_code", 400), getattr(exc, "message", str(exc))
    )


@router.get("/{chat_id}/compaction")
async def get_chat_compaction(chat_id: str) -> dict[str, Any]:
    """Запись сжатия чата (summary, agreements, styleAndRules, pins)."""
    record = await run_in_threadpool(compaction_service.get_compaction, chat_id)
    return {"compaction": record}


@router.post("/{chat_id}/compact")
async def compact_chat(chat_id: str) -> dict[str, Any]:
    """Сжимает середину диалога (между якорем и горячим хвостом) одним
    запросом к локальному LLM. Оригинальный чат GAS не изменяется."""
    try:
        record = await compaction_service.compact_chat(chat_id)
    except CompactionError as exc:
        raise _compaction_error(exc) from exc
    except LLMError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    return {"compaction": record}


@router.delete("/{chat_id}/compaction")
async def delete_chat_compaction(chat_id: str) -> dict[str, Any]:
    try:
        deleted = await run_in_threadpool(compaction_service.delete_compaction, chat_id)
    except CompactionError as exc:
        raise _compaction_error(exc) from exc
    return {"ok": True, "deleted": deleted}


class CompactionUpdateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    summary: str | None = None
    agreements: list[str] | None = None
    styleAndRules: str | None = None


@router.put("/{chat_id}/compaction")
async def put_chat_compaction(chat_id: str, payload: CompactionUpdateBody) -> dict[str, Any]:
    """Ручное редактирование выжимки: пересказ, договорённости, стиль и ГОСТы.

    Обновляются только переданные поля; закреплённые сообщения и границы
    сжатия сохраняются, ``compactedTokens`` пересчитывается.
    """
    try:
        record = await run_in_threadpool(
            compaction_service.update_compaction,
            chat_id,
            summary=payload.summary,
            agreements=payload.agreements,
            style_and_rules=payload.styleAndRules,
        )
    except CompactionError as exc:
        raise _compaction_error(exc) from exc
    return {"compaction": record}


@router.post("/{chat_id}/pin")
async def pin_message(chat_id: str, payload: PinBody) -> dict[str, Any]:
    """Закрепить/открепить сообщение (никогда не попадает в сжатие)."""
    try:
        record = await run_in_threadpool(
            compaction_service.toggle_pin_message, chat_id, payload.index
        )
    except CompactionError as exc:
        raise _compaction_error(exc) from exc
    return {"pinnedIndices": record["pinnedIndices"]}


@router.get("/{chat_id}/request-snapshot")
def get_request_snapshot(chat_id: str, key: str = Query(..., min_length=1)) -> dict[str, Any]:
    """Снимок реально отправленного запроса, привязанный к ответу модели."""
    chat_name = _chat_name_or_none(chat_id)
    if not chat_name:
        raise HTTPException(400, "Некорректный id чата")
    snapshot = request_snapshot.load_snapshot(chat_name, key)
    if snapshot is None:
        raise HTTPException(
            404,
            "Снимок запроса не найден: ответ создан до появления инспектора "
            "или метаданные были очищены.",
        )
    return snapshot


def _last_user_text(chunks: list[dict[str, Any]]) -> str:
    """Текст последнего пользовательского сообщения (без мыслей модели) — вопрос для поиска."""
    for chunk in reversed(chunks):
        if not isinstance(chunk, dict) or chunk.get("role") != "user":
            continue
        if chunk.get("isThought"):
            continue
        text = str(chunk.get("text") or "").strip()
        if text:
            return text
    return ""


@router.post("/{chat_id}/generate")
async def generate(chat_id: str, payload: GenerateBody, request: Request) -> StreamingResponse:
    incognito = bool(payload.incognito)
    if incognito:
        # Инкогнито: чат живёт только в памяти браузера — документ берём из
        # payload, без чтения с диска. Мерж с дефолтом страхует отсутствующие
        # поля; deepcopy изолирует запрос от мутаций payload.
        incoming = payload.chat if isinstance(payload.chat, dict) else {}
        raw = copy.deepcopy({**gas_store.default_chat(load_settings()), **incoming})
        chunked_raw = (
            raw.get("chunkedPrompt") if isinstance(raw.get("chunkedPrompt"), dict) else {}
        )
        if not isinstance(chunked_raw.get("chunks"), list):
            chunked_raw["chunks"] = []
        raw["chunkedPrompt"] = chunked_raw
        # Вложения фронт шлёт с tempId без base64 — восстанавливаем data из
        # UPLOAD_DIR, иначе build_messages пропустит картинку/файл мимо модели.
        hydrate_temp_inline_attachments(raw)
    else:
        raw = await run_in_threadpool(gas_store.load_raw, chat_id)
    settings = _merged_settings(raw, payload)
    if not settings.model.strip():
        raise HTTPException(
            400,
            "Модель не выбрана. Укажите модель локального API в правой панели.",
        )
    # Динамические уровни мышления: безопасно маппим уровень на поддерживаемый
    # моделью (например, "MEDIUM" для Qwen4 → "HIGH"; модели без reasoning →
    # "NONE") и запоминаем флаг nativeXhigh: для нативного xhigh Qwen4 текстовый
    # костыль «глубокого разбора» в контекст не добавляется — модель думает
    # нативно (reasoning_effort="xhigh"), а фиксация temperature и директива
    # предлагать несколько вариантов решения сохраняются.
    thinking_profile = model_thinking_profile(settings.model)
    mapped_level = resolve_model_thinking_level(settings.model, settings.thinkingLevel)
    if mapped_level != settings.thinkingLevel:
        settings.thinkingLevel = mapped_level
        settings.reasoningMode = mapped_level != "NONE"
    try:
        kept, removed_count = prepare_truncation(raw, payload.startIndex)
    except LLMError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    # Инкогнито-чат на диске не существует: chat_name=None глушит ВЕСЮ дисковую
    # логику (чат-меты, авто-тайтл, снапшоты, сводки). Важно: эфемерный id
    # «Incognito <ts>» декодируется успешно, поэтому гейт именно по payload.incognito.
    chat_name = None if incognito else _chat_name_or_none(chat_id)
    # Этап 2: одноразовые флаги steering из чат-меты:
    # - «⚡ Хватит думать, отвечай» / «✂️ Короче, без воды» → принудительно
    #   выключаем размышления для этого запуска (мгновенный финальный текст);
    # - «🐍 Проверь через Python» → thinking low + системная подсказка хода.
    steer_hint = ""
    if incognito and isinstance(payload.steerMeta, dict) and payload.steerMeta:
        # Инкогнито: чат-меты нет — флаги приходят из ответа POST /steer.
        meta = payload.steerMeta
        if meta.get("steerForceNoThinking"):
            settings.thinkingLevel = "NONE"
            settings.reasoningMode = False
        forced_level = str(meta.get("steerForceThinkingLevel") or "").strip()
        if forced_level:
            settings.thinkingLevel = normalize_thinking_level(
                forced_level, settings.thinkingLevel
            )
            settings.reasoningMode = settings.thinkingLevel != "NONE"
            steer_hint = str(meta.get("steerHint") or "")
    elif chat_name:
        try:
            meta = load_chat_meta(chat_name)
            if meta.get("steerForceNoThinking"):
                settings.thinkingLevel = "NONE"
                settings.reasoningMode = False
                set_chat_meta_value(chat_name, "steerForceNoThinking", False)
            forced_level = str(meta.get("steerForceThinkingLevel") or "").strip()
            if forced_level:
                settings.thinkingLevel = normalize_thinking_level(
                    forced_level, settings.thinkingLevel
                )
                settings.reasoningMode = settings.thinkingLevel != "NONE"
                steer_hint = str(meta.get("steerHint") or "")
                set_chat_meta_value(chat_name, "steerForceThinkingLevel", "")
                set_chat_meta_value(chat_name, "steerHint", "")
        except Exception:
            pass
    auto_title_pending = bool(
        load_chat_meta(chat_name).get("autoTitlePending") if chat_name else False
    )
    last_question = _last_user_text(kept)

    context_raw = copy.copy(raw)
    chunked = raw.get("chunkedPrompt") if isinstance(raw.get("chunkedPrompt"), dict) else {}
    context_raw["chunkedPrompt"] = {**chunked, "chunks": kept}
    context_debug: dict[str, Any] = {}
    try:
        messages = await run_in_threadpool(
            lambda: build_messages(
                context_raw,
                send_attachments=settings.sendAttachments,
                thinking_level=settings.thinkingLevel,
                native_xhigh=bool(thinking_profile.get("nativeXhigh")),
                url_context=settings.urlContext,
                chat_name=chat_name,
                chat_id=chat_id,
                debug=context_debug,
                verbosity=settings.responseVerbosity,
                clean_russian=settings.cleanRussian,
                diagnostic_mode=settings.diagnosticMode,
            )
        )
    except LLMError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except Exception as exc:
        raise HTTPException(500, f"Не удалось собрать контекст: {exc}") from exc

    # Чипс «🐍 Проверь через Python»: системная подсказка хода — сразу вызывать
    # песочницу вместо длинных рассуждений (одноразово, флаг сброшен выше).
    if steer_hint:
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "system":
                content = message.get("content")
                if isinstance(content, str):
                    message["content"] = f"{content}\n\n{steer_hint}"
                break

    global_settings = load_settings()
    api_key = str(global_settings.get("apiKey") or "")

    # CLI-агент (Харнес): флаги безопасности и рабочая папка чата. Запуск
    # разрешён только локальному ПК / доверенному устройству и только при
    # выбранной рабочей папке (workspace_dir_for) — оригинальные чаты Google
    # AI Studio защищены внутри harness_runner.validate_workspace.
    is_local = is_local_request(request)
    is_trusted = is_trusted_device(request, global_settings)
    harness_workspace = workspace_dir_for(chat_id)
    harness_preset = str(global_settings.get("harnessPreset") or DEFAULT_HARNESS_PRESET)

    # Мягкое прерывание генерации (steering): реестр активных потоков по chat_id.
    active_stream = _ACTIVE_STREAMS.get(chat_id)
    if active_stream is None:
        active_stream = _ActiveStream()
        _ACTIVE_STREAMS[chat_id] = active_stream

    async def event_stream():
        started_at = utc_now_iso()
        yield _sse(
            {
                "type": "start",
                "startedAt": started_at,
                "removedCount": removed_count,
                "messages": len(messages),
                "model": settings.model,
                "reasoningMode": settings.reasoningMode,
                "thinkingLevel": settings.thinkingLevel,
                "searchEnabled": settings.searchEnabled,
                "searchMode": settings.searchMode,
            }
        )

        # --- Live Trace: пошаговая карта запроса (trace_step SSE + снимок) ---
        trace_steps: list[dict[str, Any]] = []

        def _trace(name: str, title: str, **fields: Any) -> dict[str, Any]:
            step = {"name": name, "title": title, "at": utc_now_iso(), **fields}
            trace_steps.append(step)
            return step

        # CLI-агент (Харнес): живой лог копится в шаг Live Trace «Запуск
        # CLI-агента» — номер попытки → dict шага и буфер строк вывода. Шаг
        # мутируется на месте, поэтому снимок запроса сохранит полный лог
        # работы агента даже без открытия карточки сообщения.
        harness_live_steps: dict[int, dict[str, Any]] = {}
        harness_live_logs: dict[int, list[str]] = {}

        def _debug_blocks(with_search: bool = False) -> list[dict[str, Any]]:
            entries = [
                ("system", "System"),
                ("depth", "Depth Reminder"),
                ("compaction", "Сжатие / Защита"),
                ("local_memory", "Память: сжатые сообщения чата"),
                ("global_memory", "Память: глобальный RAG"),
                ("url", "URL / YouTube"),
                ("history", "История диалога"),
            ]
            if with_search:
                entries.insert(2, ("search", "Web Search / Deep Research"))
                entries.insert(3, ("shopping", "Вайб-шопинг: анализ товаров"))
            blocks = []
            for key, label in entries:
                info = context_debug.get(key) if isinstance(context_debug.get(key), dict) else {}
                text = str(info.get("text") or "")
                blocks.append(
                    {
                        "key": key,
                        "label": label,
                        "tokens": int(info.get("tokens") or 0),
                        "chars": int(info.get("chars") or 0),
                        "text": text[:6000],
                        "truncated": len(text) > 6000,
                    }
                )
            return blocks

        base_blocks = _debug_blocks()
        yield _sse(
            {
                "type": "trace_step",
                **_trace(
                    "context_built",
                    "Контекст собран",
                    tokens=sum(block["tokens"] for block in base_blocks),
                    blocks=base_blocks,
                    note="Веб-поиск будет добавлен отдельно" if settings.searchEnabled else "",
                ),
            }
        )

        # Шаг 6.1А-2: сжатие / защитный срез огромного архива — шаг Live Trace.
        comp_info = (
            context_debug.get("compaction")
            if isinstance(context_debug.get("compaction"), dict)
            else {}
        )
        if comp_info.get("mode") == "compacted":
            yield _sse(
                {
                    "type": "trace_step",
                    **_trace(
                        "compaction_applied",
                        "Сжатие применено: <session_summary>",
                        savedTokens=int(comp_info.get("savedTokens") or 0),
                        droppedMessages=int(comp_info.get("droppedCount") or 0),
                        note=(
                            "Якорь начала + закреплённые + компактный блок summary + "
                            "горячий хвост — середина диалога сжата."
                        ),
                    ),
                }
            )
        elif comp_info.get("mode") == "guard":
            yield _sse(
                {
                    "type": "trace_step",
                    **_trace(
                        "compaction_guard",
                        "⚠ Защитный срез середины истории",
                        warning=True,
                        savedTokens=int(comp_info.get("savedTokens") or 0),
                        droppedMessages=int(comp_info.get("droppedCount") or 0),
                        note=(
                            "Чат больше 85 000 токенов и ещё не сжат: середина убрана "
                            "(якорь + документные/закреплённые + хвост ~18K), чтобы не "
                            "переполнить окно модели. Нажмите «Сжать чат» для постоянного summary."
                        ),
                    ),
                }
            )

        # --- Шаг 6.3: Query Expansion + подтяжка памяти (только в памяти запроса,
        # в JSON чата на диске эти блоки никогда не сохраняются) ---
        # Инкогнито: память полностью отключена — ни записей сжатия, ни RAG.
        compacted_until = 0
        if not incognito:
            try:
                comp_record = await run_in_threadpool(compaction_service.get_compaction, chat_id)
                compacted_until = int(comp_record.get("compactedUntilIndex") or 0)
            except Exception:
                compacted_until = 0

        def _memory_step(scope: str, title: str, info: dict[str, Any], block: str, note: str = "") -> dict[str, Any]:
            """Шаг Live Trace ``memory_search``: синонимы, найденные чанки (чат,
            дата, релевантность, вес в токенах и сам текст), реранкер, токены."""
            found_chunks: list[dict[str, Any]] = []
            for source in (info.get("results") or []):
                snippet = str(source.get("snippet") or "")
                date = ""
                try:
                    mtime = float(source.get("chatMtime") or 0)
                    if mtime > 0:
                        date = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
                except (TypeError, ValueError, OSError):
                    date = ""
                found_chunks.append(
                    {
                        "chatTitle": str(source.get("chatTitle") or ""),
                        "frameIndex": int(source.get("frameIndex") or 0),
                        "date": date,
                        "score": float(source.get("score") or 0.0),
                        "rerankScore": float(source.get("rerankScore") or 0.0),
                        "vectorScore": float(source.get("vectorScore") or 0.0),
                        "statusLabel": str(source.get("statusLabel") or ""),
                        "tokens": count_tokens(snippet) if snippet else 0,
                        "snippet": snippet,
                    }
                )
            return _trace(
                "memory_search",
                title,
                scope=scope,
                queries=list(info.get("queries") or []),
                memorySources=found_chunks,
                found=len(info.get("results") or []),
                tokens=count_tokens(block) if block else 0,
                compactedUntil=compacted_until if scope == "local" else None,
                error=str(info.get("error") or ""),
                note=note,
            )

        # Авто-поиск по сжатым старым сообщениям этого же чата (compacted > 0).
        # Инкогнито: compacted_until всегда 0, но гейм дублируем явно.
        local_block = ""
        if compacted_until > 0 and last_question and not incognito:
            local_info = await memory_retriever.retrieve_chat_local_memory(
                chat_id, last_question, compacted_until
            )
            local_block = build_local_memory_block(local_info.get("results") or [])
            if local_block:
                insert_near_session_summary(messages, local_block)
                context_debug["local_memory"] = {
                    "tokens": count_tokens(local_block),
                    "chars": len(local_block),
                    "text": local_block,
                }
            yield _sse(
                {
                    "type": "trace_step",
                    **_memory_step(
                        "local",
                        "Память: поиск по сжатым сообщениям чата",
                        local_info,
                        local_block,
                        note=(
                            f"Ищем только старые (сжатые) сообщения этого чата "
                            f"(индексы ≤ {compacted_until}); блок вставлен рядом с <session_summary>."
                        ),
                    ),
                }
            )

        # Эфемерный глобальный RAG по другим чатам — только по флагу useGlobalMemory.
        # Инкогнито: подмешивание памяти из других чатов запрещено.
        if payload.useGlobalMemory and last_question and not incognito:
            global_info = await memory_retriever.retrieve_global_memory(last_question, chat_id)
            global_block = build_global_memory_block(global_info.get("results") or [])
            if global_block:
                append_to_last_user(messages, global_block)
                context_debug["global_memory"] = {
                    "tokens": count_tokens(global_block),
                    "chars": len(global_block),
                    "text": global_block,
                }
            yield _sse(
                {
                    "type": "trace_step",
                    **_memory_step(
                        "global",
                        "Память: глобальный поиск по другим чатам",
                        global_info,
                        global_block,
                        note=(
                            "Одноразовые выдержки из других чатов: изоляция роли и стиля, "
                            "в историю чата не сохраняются."
                        ),
                    ),
                }
            )

        # --- Веб-поиск перед генерацией (5.1) / Deep Research 2–3 раунда (5.2) ---
        search_info: dict[str, Any] | None = None
        search_rounds: list[dict[str, Any]] = []
        search_error = ""
        # «Вайб-шопинг» (Этап 2): настройки витрины уровня чата накладываются
        # на глобальные — ключи провайдера поиска не меняются.
        search_settings = {
            **global_settings,
            "vibeShoppingMode": settings.vibeShoppingMode,
            "shopScope": settings.shopScope,
            "shopCity": settings.shopCity,
        }
        if settings.searchEnabled:
            question = last_question
            if question:
                yield _sse(
                    {
                        "type": "search_start",
                        "mode": settings.searchMode,
                        "round": 1,
                        "maxRounds": (
                            SEARCH_DEEP_ROUNDS if settings.searchMode == "deep" else 1
                        ),
                    }
                )
                last_round = 0
                try:
                    async for search_event in iter_search_events(
                        question,
                        search_mode=settings.searchMode,
                        base_url=settings.baseUrl,
                        api_key=api_key,
                        model=settings.model,
                        settings=search_settings,
                    ):
                        if search_event["type"] == "round":
                            last_round = int(search_event["round"])
                            search_rounds.append(
                                {
                                    "round": last_round,
                                    "queries": list(search_event.get("queries") or []),
                                    "found": int(search_event.get("found") or 0),
                                    "totalSources": int(
                                        search_event.get("totalSources") or 0
                                    ),
                                }
                            )
                            yield _sse(
                                {
                                    "type": "search_round",
                                    "round": last_round,
                                    "queries": search_event["queries"],
                                    "found": search_event["found"],
                                    "totalSources": search_event["totalSources"],
                                }
                            )
                            yield _sse(
                                {
                                    "type": "trace_step",
                                    **_trace(
                                        "search_round_start",
                                        f"Раунд {last_round}: поисковые запросы",
                                        round=last_round,
                                        queries=list(search_event.get("queries") or []),
                                        reason=str(search_event.get("reason") or ""),
                                        thought=str(search_event.get("thought") or ""),
                                    ),
                                }
                            )
                            round_diag = (
                                search_event.get("diagnostics")
                                if isinstance(search_event.get("diagnostics"), dict)
                                else {}
                            )
                            query_results = []
                            for query, info in (round_diag.get("queries") or {}).items():
                                info = info if isinstance(info, dict) else {}
                                attempts = info.get("attempts") or []
                                error_text = str(info.get("error") or "")
                                query_results.append(
                                    {
                                        "query": str(query),
                                        "status": (
                                            "error"
                                            if error_text
                                            else "fallback"
                                            if len(attempts) > 1
                                            else "ok"
                                        ),
                                        "provider": str(info.get("used") or ""),
                                        "error": error_text,
                                        "attempts": len(attempts),
                                    }
                                )
                            if not query_results and search_event.get("queries"):
                                query_results = [
                                    {"query": str(q), "status": "ok", "provider": "", "error": "", "attempts": 1}
                                    for q in search_event["queries"]
                                ]
                            yield _sse(
                                {
                                    "type": "trace_step",
                                    **_trace(
                                        "search_query_result",
                                        f"Раунд {last_round}: результаты",
                                        round=last_round,
                                        found=int(search_event.get("found") or 0),
                                        totalSources=int(search_event.get("totalSources") or 0),
                                        error=str(round_diag.get("error") or ""),
                                        queries=query_results,
                                    ),
                                }
                            )
                        elif search_event["type"] == "decision":
                            # Анализ после раунда: решение модели + её мысли
                            # (полный блок размышлений — в поле thought).
                            yield _sse(
                                {
                                    "type": "trace_step",
                                    **_trace(
                                        "search_round_decision",
                                        str(
                                            search_event.get("decision")
                                            or f"Анализ после Раунда {search_event.get('afterRound')}"
                                        ),
                                        round=int(search_event.get("afterRound") or 0) or None,
                                        reason=str(search_event.get("reason") or ""),
                                        thought=str(search_event.get("thought") or ""),
                                    ),
                                }
                            )
                        else:
                            search_info = {
                                "queries": search_event["queries"],
                                "sources": search_event["sources"],
                                # Медиа-карточки (videos / images) — если запрос
                                # был про видео/стримы/обзоры/музыку/картинки.
                                "media": search_event.get("media") or {},
                                # Витрина «Вайб-шопинг» — карточки товаров и
                                # флаг капчи (кнопка «открыть профиль браузера»).
                                "products": search_event.get("products") or [],
                                "captcha_required": bool(
                                    search_event.get("captcha_required")
                                ),
                            }
                except SearchError as exc:
                    search_error = exc.message
                    yield _sse(
                        {"type": "trace_step", **_trace("search_error", "Ошибка поиска", error=exc.message)}
                    )
                    yield _sse({"type": "search_error", "message": exc.message})
                except Exception as exc:
                    search_error = f"Ошибка веб-поиска: {exc}"
                    yield _sse(
                        {"type": "trace_step", **_trace("search_error", "Ошибка поиска", error=search_error)}
                    )
                    yield _sse(
                        {"type": "search_error", "message": search_error}
                    )
                if search_info and search_info["sources"]:
                    search_block = build_search_block(search_info["sources"])
                    append_to_last_user(messages, search_block)
                    context_debug["search"] = {
                        "tokens": count_tokens(search_block),
                        "chars": len(search_block),
                        "text": search_block,
                    }
                    # Источники для SSE: кроме title/url/domain — сниппет (для
                    # ховер-тултипов) и метаданные (канал/автор, дата публикации).
                    done_sources: list[dict[str, Any]] = []
                    for source in search_info["sources"]:
                        item: dict[str, Any] = {
                            "title": source["title"],
                            "url": source["url"],
                            "domain": source["domain"],
                            "tokens": source["tokens"],
                            "snippet": str(source.get("snippet") or "")[:240],
                        }
                        author = str(source.get("author") or "")
                        if author:
                            item["author"] = author
                        published = str(source.get("publishedDate") or "")
                        if published:
                            item["publishedDate"] = published
                        done_sources.append(item)
                    yield _sse(
                        {
                            "type": "search_done",
                            "round": last_round,
                            "queries": search_info["queries"],
                            "sources": done_sources,
                            # Медиа-карточки для фронтенда (videos / images).
                            "media": search_info.get("media") or {},
                            # Витрина «Вайб-шопинг»: товары + капча.
                            "products": search_info.get("products") or [],
                            "captcha_required": bool(
                                search_info.get("captcha_required")
                            ),
                        }
                    )
                else:
                    yield _sse(
                        {
                            "type": "search_done",
                            "round": last_round,
                            "queries": [],
                            "sources": [],
                            "media": {},
                            # Товары возможны и без источников (режим «Включён»).
                            "products": (search_info or {}).get("products") or [],
                            "captcha_required": bool(
                                (search_info or {}).get("captcha_required")
                            ),
                        }
                    )

                # Вайб-шопинг (Этап 3): карточки товаров → контекст финального
                # ответа + строгий протокол инженерного анализа. Добавляем
                # НЕЗАВИСИМО от выдержек поиска: в режиме «Включён» товары
                # возможны и без источников (вектор A/B не нашёл страниц).
                shop_products = (search_info or {}).get("products") or []
                if shop_products:
                    shopping_block = build_shopping_block(
                        shop_products, settings=search_settings
                    )
                    if shopping_block:
                        append_to_last_user(messages, shopping_block)
                        context_debug["shopping"] = {
                            "tokens": count_tokens(shopping_block),
                            "chars": len(shopping_block),
                            "text": shopping_block,
                        }

        if search_info and search_info["sources"]:
            yield _sse(
                {
                    "type": "trace_step",
                    **_trace(
                        "search_result",
                        "Страницы прочитаны",
                        tokens=int((context_debug.get("search") or {}).get("tokens") or 0),
                        sources=[
                            {
                                "title": str(source.get("title") or "")[:180],
                                "url": str(source.get("url") or ""),
                                "domain": str(source.get("domain") or ""),
                                "tokens": int(source.get("tokens") or 0),
                                "chars": len(str(source.get("snippet") or "")),
                            }
                            for source in search_info["sources"]
                        ],
                    ),
                }
            )
        prompt_blocks = _debug_blocks(with_search=True)
        yield _sse(
            {
                "type": "trace_step",
                **_trace(
                    "prompt_ready",
                    "Итоговый промпт готов",
                    tokens=sum(block["tokens"] for block in prompt_blocks),
                    blocks=prompt_blocks,
                ),
            }
        )

        final: dict[str, Any] | None = None
        steered = False
        # Мост отмены CLI-агента: POST /steer выставляет bool-флаг
        # active_stream.cancel; фоновая задача превращает его в asyncio.Event,
        # который stream_harness опрашивает и убивает процесс агента.
        harness_cancel_event = asyncio.Event()
        # Ссылка для POST /cancel: кнопка «Остановить» выставляет этот Event и
        # убивает дерево процессов харнеса немедленно, не дожидаясь опроса моста.
        active_stream.harness_cancel_event = harness_cancel_event

        def _note_harness_pid(pid: int) -> None:
            active_stream.harness_pid = pid

        def _note_harness_window(log_file: Path, exit_file: Path) -> None:
            # Реестр окон живого лога: новое окно этого чата. Если предыдущая
            # пауза («⏸») оставила окно открытым — закрываем его сироту STOP-ом,
            # чтобы в окне всегда был ровно один актуальный лог.
            old = _HARNESS_WINDOWS.get(chat_id)
            if old is not None and old.paused:
                write_harness_sentinel(old.exit_file, f"STOP:{_sentinel_nonce()}")
            _HARNESS_WINDOWS[chat_id] = _HarnessWindow(log_file, exit_file)

        async def _harness_cancel_bridge() -> None:
            while not active_stream.cancel:
                await asyncio.sleep(0.1)
            harness_cancel_event.set()

        cancel_watcher: asyncio.Task[None] | None = (
            asyncio.create_task(_harness_cancel_bridge()) if payload.harnessEnabled else None
        )
        # Накопление частичного ответа для steering: обрываем поток по флагу
        # cancel и сохраняем уже сгенерированные <think> + выполненные Python-шаги.
        # Буферы живут в active_stream — их может прочитать /thinking-thread,
        # если отменённый поток ещё не успел сохранить чанк на диск (гонка).
        # Явная ссылка на генератор: в finally ниже она закрывается принудительно
        # (aclose), чтобы оборвать летящий запрос к LM Studio и дерево процессов
        # CLI-агента сразу, а не ждать GC-финализации асинхронного генератора.
        completion = iter_completion_with_python(
            base_url=settings.baseUrl,
            api_key=api_key,
            model=settings.model,
            messages=messages,
            thinking_level=settings.thinkingLevel,
            temperature=settings.temperature,
            top_p=settings.topP,
            max_output_tokens=settings.maxOutputTokens,
            python_mode=payload.pythonMode,
            chat_id=chat_id,
            question_text=last_question,
            chat_raw=context_raw,
            verbosity=settings.responseVerbosity,
            harness_enabled=payload.harnessEnabled,
            harness_workspace_dir=str(harness_workspace) if harness_workspace else None,
            is_local=is_local,
            is_trusted=is_trusted,
            cancel_event=harness_cancel_event,
            harness_settings=global_settings,
            harness_preset=harness_preset,
            harness_process_callback=_note_harness_pid,
            harness_window_callback=_note_harness_window,
        )
        # Программа́ет «Чистый русский» (страховка директивы cleanRussian):
        # CJK-иероглифы и склейки кириллицы/латиницы чистим в SSE-дельтах;
        # ```-блоки и URL не трогаем. Хвост слова фильтр удерживает до
        # следующего чанка — пустая дельта не отдаётся клиенту, но цикл
        # продолжается (проверка cancel ниже выполняется как обычно).
        clean_filter = CleanRussianStreamFilter() if settings.cleanRussian else None
        try:
            async for event in completion:
                etype = str(event.get("type") or "")
                emit = True
                if etype == "content_delta":
                    text = str(event.get("text") or "")
                    if clean_filter is not None:
                        text = clean_filter.feed(text)
                        emit = bool(text)
                    if text:
                        event = {**event, "text": text}
                    active_stream.buffer_content.append(text)
                elif etype == "reasoning_delta":
                    active_stream.buffer_reasoning.append(str(event.get("text") or ""))
                elif etype == "python_result":
                    active_stream.buffer_runs.append(
                        {
                            key: value
                            for key, value in event.items()
                            if key != "type"
                        }
                    )
                elif etype == "harness_result":
                    active_stream.buffer_harness_runs.append(
                        {
                            key: value
                            for key, value in event.items()
                            if key != "type"
                        }
                    )
                if active_stream.cancel:
                    steered = True
                    break
                if etype == "final":
                    final = event
                    continue
                if etype == "python_ready":
                    yield _sse(
                        {
                            "type": "trace_step",
                            **_trace(
                                "python_ready",
                                "Python-песочница готова",
                                detail="; ".join(str(name) for name in event.get("files") or [])
                                or "файлы чата в песочнице не найдены",
                            ),
                        }
                    )
                    continue
                if etype == "python_start":
                    yield _sse(
                        {
                            "type": "trace_step",
                            **_trace(
                                "python_run",
                                f"Запуск Python (попытка {event.get('attempt')}/{event.get('maxAttempts')})",
                                code=str(event.get("code") or ""),
                            ),
                        }
                    )
                    yield _sse(event)
                    continue
                if etype == "python_result":
                    stdout = str(event.get("stdout") or "")
                    stderr = str(event.get("stderr") or "")
                    yield _sse(
                        {
                            "type": "trace_step",
                            **_trace(
                                "python_run",
                                f"Python {'выполнился' if event.get('success') else 'завершился с ошибкой'}"
                                f" (попытка {event.get('attempt')})",
                                durationMs=int(event.get("durationMs") or 0),
                                stdout=stdout[:4000],
                                stderr=stderr[:4000],
                                charts=len(event.get("images") or []),
                                files=[
                                    str(f.get("name") or "")
                                    for f in event.get("outputFiles") or []
                                ],
                            ),
                        }
                    )
                    yield _sse(event)
                    continue
                if etype == "harness_ready":
                    yield _sse(
                        {
                            "type": "trace_step",
                            **_trace(
                                "harness_ready",
                                f"CLI-агент готов ({event.get('preset')})",
                                workspace=str(event.get("workspace") or ""),
                            ),
                        }
                    )
                    continue
                if etype == "harness_start":
                    attempt = int(event.get("attempt") or 0)
                    # Новая попытка = новый запуск агента: sid предыдущей сессии
                    # больше не актуален (обнаружение начнётся заново).
                    active_stream.harness_session_id = None
                    harness_live_logs[attempt] = []
                    start_step = _trace(
                        "harness_run",
                        f"Запуск CLI-агента {event.get('preset')}"
                        f" (попытка {event.get('attempt')}/{event.get('maxAttempts')})",
                        attempt=attempt,
                        prompt=str(event.get("prompt") or "")[:4000],
                        output="",
                    )
                    harness_live_steps[attempt] = start_step
                    yield _sse({"type": "trace_step", **start_step})
                    yield _sse(event)
                    continue
                if etype == "harness_session":
                    # Обнаруженный session_id opencode: сохраняем для steering
                    # «Вклиниться в агента» (продолжение сессии mid-run).
                    sid = str(event.get("sessionId") or "").strip()
                    if sid:
                        active_stream.harness_session_id = sid
                    yield _sse(event)
                    continue
                if etype == "harness_result":
                    # run_record несёт sessionId (если сессия была обнаружена):
                    # подстраховка — буфер/active_stream получают sid даже если
                    # событие harness_session не успело пройти (обрыв соединения).
                    result_sid = str(event.get("sessionId") or "").strip()
                    if result_sid:
                        active_stream.harness_session_id = result_sid
                    yield _sse(
                        {
                            "type": "trace_step",
                            **_trace(
                                "harness_run",
                                f"CLI-агент {event.get('preset')}: "
                                + (
                                    "прерван пользователем"
                                    if event.get("cancelled")
                                    else "завершился"
                                    if event.get("success")
                                    else "завершился с ошибкой"
                                )
                                + f" (попытка {event.get('attempt')})",
                                attempt=int(event.get("attempt") or 0),
                                durationMs=int(event.get("durationMs") or 0),
                                error=str(event.get("error") or ""),
                                # Полный итоговый лог работы агента — тот же
                                # output, что уходит в карточку сообщения
                                # (на бэкенде уже ограничен хвостом строк/символов).
                                output=str(event.get("output") or ""),
                            ),
                        }
                    )
                    yield _sse(event)
                    continue
                if etype == "harness_log":
                    # Живой лог CLI-агента: строка дописывается в накапливаемый
                    # output шага Live Trace «Запуск CLI-агента» (то же поле,
                    # что и у деталей шагов Python-песочницы), затем событие
                    # транслируется как есть в живую карточку запуска.
                    attempt = int(event.get("attempt") or 0)
                    live_step = harness_live_steps.get(attempt)
                    if live_step is not None:
                        buf = harness_live_logs.setdefault(attempt, [])
                        buf.append(str(event.get("line") or ""))
                        live_step["output"] = "\n".join(buf[-HARNESS_LOG_MAX_LINES:])
                    yield _sse(event)
                    continue
                if emit:
                    yield _sse(event)
        except asyncio.CancelledError:
            raise
        except LLMError as exc:
            yield _sse({"type": "error", "message": exc.message})
            return
        except Exception as exc:
            yield _sse({"type": "error", "message": f"Ошибка генерации: {exc}"})
            return
        finally:
            if cancel_watcher is not None:
                cancel_watcher.cancel()
            # «Остановить» (abort SSE-соединения) НЕ вызывает /steer —
            # active_stream.cancel может остаться False и мост выше не выставит
            # harness_cancel_event. Выставляем его безусловно: stream_harness
            # убьёт дерево процессов CLI-агента (taskkill /F /T) в течение одного
            # цикла опроса, даже если GC-финализация генераторов затянется.
            harness_cancel_event.set()
            # PID харнеса больше не актуален: стрим завершился, /cancel не должен
            # добивать процесс по устаревшему (возможно, переиспользованному) PID.
            active_stream.harness_pid = None
            # Мгновенный обрыв: GeneratorExit проталкивается в
            # iter_completion_with_python — закрываются stream_harness (убивает
            # opencode/claude/gemini) и stream_completion (обрывает летящий
            # HTTP-запрос к LM Studio), не дожидаясь сборщика мусора.
            try:
                await completion.aclose()
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — teardown не роняет поток
                pass

        # Хвост «Чистого русского»: удержанные фильтром символы (окончание
        # слова на стыке чанков) нормализуем и отдаём финальной дельтой; в
        # буфер — чтобы steered-сохранение и /thinking-thread видели весь текст.
        if clean_filter is not None:
            tail = clean_filter.flush()
            if tail:
                active_stream.buffer_content.append(tail)
                yield _sse({"type": "content_delta", "text": tail})

        # --- Мягкое прерывание (steering): сохраняем частичный результат ---
        if steered:
            steer_reasoning = "".join(active_stream.buffer_reasoning).strip()
            steer_content = _strip_python_blocks("".join(active_stream.buffer_content))
            steer_runs = list(active_stream.buffer_runs)
            steer_harness_runs = list(active_stream.buffer_harness_runs)
            saved_partial = False
            if incognito:
                # Инкогнито: на диске писать нечего. Эфемерный POST /steer сам
                # материализует частичные буферы в чанки (он ждёт partial_done и
                # читает целые буферы active_stream), а SSE-хендлер фронта лишь
                # чистит состояние стриминга.
                pass
            elif active_stream.pause_done.is_set():
                # Пауза («Обсудить в мыслях») уже материализовала этот буфер в
                # чанк модели — повторная запись создала бы дубль  («МЫСЛЬ 1
                # + МЫСЛЬ 2»). Пропускаем сохранение.
                saved_partial = True
            else:
                # Доп. защита: если в JSON уже сохранена мысль с таким же
                # текстом (последний ход модели), не дублируем её.
                if steer_reasoning:
                    try:
                        current = await run_in_threadpool(gas_store.load_raw, chat_id)
                        cur_chunked = (
                            current.get("chunkedPrompt")
                            if isinstance(current.get("chunkedPrompt"), dict)
                            else {}
                        )
                        cur_chunks = (
                            cur_chunked.get("chunks")
                            if isinstance(cur_chunked.get("chunks"), list)
                            else []
                        )
                        if _last_thought_text(cur_chunks) == steer_reasoning:
                            steer_reasoning = ""
                    except Exception:
                        pass
                # Этап 2: сохраняем и Python-шаги, и запуски CLI-агента,
                # даже если текста ещё нет.
                if steer_reasoning or steer_content or steer_runs or steer_harness_runs:
                    try:
                        partial_chunks = make_generated_chunks(
                            steer_reasoning,
                            steer_content,
                            started_at=started_at,
                            finished_at=utc_now_iso(),
                            finish_reason="STOP",
                            python_runs=steer_runs or None,
                            harness_runs=steer_harness_runs or None,
                            steered=True,
                        )
                        raw["chunkedPrompt"]["chunks"] = kept + partial_chunks
                        run_settings = (
                            raw.get("runSettings")
                            if isinstance(raw.get("runSettings"), dict)
                            else {}
                        )
                        run_settings["localApi"] = settings.model_dump()
                        raw["runSettings"] = run_settings
                        await run_in_threadpool(gas_store.save_document, chat_id, raw)
                        saved_partial = True
                    except Exception:
                        # Инструкцию пользователя всё равно добавит POST /steer.
                        pass
            active_stream.partial_done.set()
            yield _sse({"type": "steered", "saved": saved_partial})
            return

        if final is None:
            yield _sse({"type": "error", "message": "Поток завершился без результата"})
            return
        reasoning = str(final.get("reasoning") or "")
        content = str(final.get("content") or "")
        if settings.cleanRussian:
            # Программа́ет «Чистый русский» для СОХРАНЁННОГО ответа: final
            # собирается из сырых текстов шагов ReAct, стрим-фильтр чистил
            # только дельты — здесь та же нормализация для всего текста
            # (```-блоки и URL не трогаются, идемпотентно к уже чищеному).
            content = normalize_clean_russian(content)
        if search_info:
            # Защита от двойных источников: если модель всё-таки сгенерировала
            # в конце раздел «Источники»/«Ссылки» (инструкция build_search_block
            # его запрещает, UI рендерит карточки сам) — вырезаем дубль.
            content = strip_trailing_sources(content)
        python_runs = list(final.get("pythonRuns") or []) or None
        harness_runs = list(final.get("harnessRuns") or []) or None
        warning = None
        python_warning = str(final.get("pythonWarning") or "")
        harness_warning = str(final.get("harnessWarning") or "")
        if not reasoning.strip() and not content.strip() and not harness_runs:
            yield _sse(
                {
                    "type": "error",
                    "message": "Модель вернула пустой ответ. Проверьте модель и настройки.",
                }
            )
            return
        if not content.strip() and reasoning.strip():
            warning = "Модель вернула только reasoning, без финального текста."
        for extra_warning in (python_warning, harness_warning):
            if extra_warning:
                warning = f"{warning} {extra_warning}".strip() if warning else extra_warning
        finished_at = str(final.get("finishedAt") or utc_now_iso())
        started_at_final = str(final.get("startedAt") or started_at)
        try:
            grounding_metadata = None
            if search_info:
                grounding_metadata = build_grounding_metadata(
                    search_info["queries"],
                    search_info["sources"],
                    content,
                    # Медиа-карточки (videos/images) — в groundingMetadata, чтобы
                    # галерея работала и в сохранённом чате, не только в SSE.
                    media=search_info.get("media") or None,
                    # Витрина «Вайб-шопинг»: карточки товаров + флаг капчи.
                    products=search_info.get("products") or None,
                    captcha_required=bool(search_info.get("captcha_required")),
                )
            new_chunks = make_generated_chunks(
                reasoning,
                content,
                started_at=started_at_final,
                finished_at=finished_at,
                finish_reason=str(final.get("finishReason") or "STOP"),
                grounding_metadata=grounding_metadata,
                python_runs=python_runs,
                harness_runs=harness_runs,
            )
            raw["chunkedPrompt"]["chunks"] = kept + new_chunks
            run_settings = raw.get("runSettings") if isinstance(raw.get("runSettings"), dict) else {}
            run_settings["temperature"] = settings.temperature
            run_settings["topP"] = settings.topP
            run_settings["maxOutputTokens"] = (
                THINKING_MAX_OUTPUT_TOKENS
                if settings.thinkingLevel != "NONE"
                else settings.maxOutputTokens
            )
            run_settings["localApi"] = settings.model_dump()
            run_settings["thinkingLevel"] = GAS_THINKING_BY_LEVEL.get(
                settings.thinkingLevel, "THINKING_HIGH"
            )
            raw["runSettings"] = run_settings
            doc = None if incognito else await run_in_threadpool(
                gas_store.save_document, chat_id, raw
            )
        except Exception as exc:
            yield _sse({"type": "error", "message": f"Не удалось сохранить ответ: {exc}"})
            return

        # --- Инспектор запроса: компактный снимок в data/chat_meta/ ---
        # Инкогнито: файла чата нет — снимок строится в памяти и уходит инлайн
        # в done-событие (фронт хранит его в эфемерном документе).
        inline_snapshot: dict[str, Any] | None = None
        if chat_name or incognito:
            try:
                search_sources = [
                    {
                        "title": source.get("title"),
                        "url": source.get("url"),
                        "domain": source.get("domain"),
                        "tokens": int(source.get("tokens") or 0),
                    }
                    for source in (search_info or {}).get("sources") or []
                ]
                snapshot = request_snapshot.build_snapshot(
                    answer_key=finished_at,
                    chat_id=chat_id,
                    chat_title=chat_name or "Инкогнито-чат",
                    model=settings.model,
                    started_at=started_at_final,
                    finished_at=finished_at,
                    usage=final.get("usage") if isinstance(final.get("usage"), dict) else None,
                    search={
                        "mode": settings.searchMode if settings.searchEnabled else "off",
                        "queries": list((search_info or {}).get("queries") or []),
                        "sources": search_sources,
                        "rounds": search_rounds,
                        "error": search_error,
                    },
                    debug=context_debug,
                    messages=messages,
                    trace_steps=trace_steps,
                )
                if chat_name:
                    await run_in_threadpool(request_snapshot.save_snapshot, chat_name, snapshot)
                else:
                    inline_snapshot = snapshot
            except Exception:
                # Инспектор не должен ломать сохранение ответа.
                pass

        if doc is None:
            # Инкогнито: готовый документ отдаём как есть — сырые чанки клиента
            # (_localAsset вложения) целы, сводка строится в памяти без диска.
            yield _sse(
                {
                    "type": "done",
                    "id": chat_id,
                    "chat": raw,
                    "summary": gas_store.build_summary_for_chat(chat_id, "", raw),
                    "revision": "",
                    "title": "",
                    "requestKeys": [],
                    "removedCount": removed_count,
                    "finishReason": final.get("finishReason") or "STOP",
                    "usage": final.get("usage"),
                    "maxTokens": final.get("maxTokens"),
                    "warning": warning,
                    "snapshot": inline_snapshot,
                }
            )
            return

        # --- Авто-название черновика после первого сообщения ---
        final_doc = doc
        final_chat_id = chat_id
        final_chat_name = chat_name or doc["title"]
        if auto_title_pending and chat_name and last_question:
            try:
                generated_title = await generate_chat_title(
                    base_url=settings.baseUrl,
                    api_key=api_key,
                    model=settings.model,
                    user_text=last_question,
                )
            except Exception:
                generated_title = ""
            title_value = generated_title or fallback_title(last_question)
            if title_value:
                try:
                    renamed = await run_in_threadpool(
                        gas_store.rename_chat, chat_id, title_value
                    )
                    final_doc = renamed
                    final_chat_id = renamed["id"]
                    final_chat_name = renamed["title"]
                    set_chat_meta_value(final_chat_name, "autoTitlePending", False)
                except Exception:
                    pass

        yield _sse(
            {
                "type": "done",
                "id": final_chat_id,
                "chat": final_doc["chat"],
                "summary": final_doc["summary"],
                "revision": final_doc["revision"],
                "title": final_doc["title"],
                "requestKeys": request_snapshot.list_keys(final_chat_name),
                "removedCount": removed_count,
                "finishReason": final.get("finishReason") or "STOP",
                "usage": final.get("usage"),
                "maxTokens": final.get("maxTokens"),
                "warning": warning,
            }
        )

    async def tracked_event_stream():
        try:
            async for chunk in event_stream():
                yield chunk
        finally:
            # Поток завершился по любой причине (done/error/steered/обрыв):
            # /thinking-thread и /steer больше не будут ждать partial_done
            # впустую, если генерация уже закончилась без сохранения partial.
            active_stream.partial_done.set()
            if _ACTIVE_STREAMS.get(chat_id) is active_stream:
                del _ACTIVE_STREAMS[chat_id]
            # Реестр окон живого лога: запись убираем, НО окно «⏸ Пауза»
            # остаётся в реестре — генерация завершена, а окно продолжает
            # стримить лог и ждёт вопроса («Спросить» дописывает его в тот же
            # файл; «Завершить» закрывает окно STOP-маркером).
            win = _HARNESS_WINDOWS.get(chat_id)
            if win is not None and not win.paused:
                _HARNESS_WINDOWS.pop(chat_id, None)

    return StreamingResponse(
        tracked_event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/{chat_id}/steer")
async def steer_chat(chat_id: str, payload: SteerBody) -> dict[str, Any]:
    """Мягкое прерывание генерации (Шаг 9, 1 шаг steering).

    Выставляет cancel-флаг активной генерации, ждёт сохранения частичных
    <think>/Python-шагов в JSON чата, затем добавляет компактную инструкцию
    пользователя и сохраняет документ. Фронтенд сразу возобновляет генерацию
    от последнего пользовательского сообщения (накопленный прогресс виден
    модели в истории чата).
    """
    active = _ACTIVE_STREAMS.get(chat_id)
    if active is None:
        raise HTTPException(409, "В этом чате сейчас нет активной генерации")
    text = payload.text.strip()
    if not text:
        raise HTTPException(400, "Пустая инструкция для steering")
    # Компактная плашка: короткая метка чанка (isSteer/steerLabel) + одноразовые
    # чат-меты уровня мышления для следующего generate() («Хватит думать» /
    # «Короче, без воды» → thinking off; «Проверь через Python» → low + хинт).
    steer_label, steer_meta = _steer_chip_profile(text, payload.forceAnswer)
    # Эфемерный чат (инкогнито): файла на диске нет — _chat_name_or_none всё равно
    # декодирует «Incognito <ts>», поэтому проверяем существование файла чата.
    try:
        gas_store.resolve_path(chat_id)
        ephemeral = False
    except gas_store.ChatNotFoundError:
        ephemeral = True
    chat_name = None if ephemeral else _chat_name_or_none(chat_id)
    if chat_name and steer_meta:
        try:
            for key, value in steer_meta.items():
                set_chat_meta_value(chat_name, key, value)
        except Exception:
            pass
    active.cancel = True
    active.correction = text
    try:
        await asyncio.wait_for(active.partial_done.wait(), timeout=30)
    except (asyncio.TimeoutError, TimeoutError):
        # Поток не успел сохраниться (например, прерван на этапе веб-поиска) —
        # инструкцию всё равно добавляем к текущему состоянию чата.
        pass
    if ephemeral:
        # Инкогнито: частичные буферы материализуем ЗДЕСЬ (стрим уже выставил
        # partial_done, буферы active_stream целы) и возвращаем чанки фронту —
        # на диск ничего не пишем. Фронт добавит их к эфемерному документу.
        now = utc_now_iso()
        partial_chunks: list[dict[str, Any]] = []
        steer_reasoning = "".join(active.buffer_reasoning).strip()
        steer_content = _strip_python_blocks("".join(active.buffer_content))
        steer_runs = list(active.buffer_runs)
        steer_harness_runs = list(active.buffer_harness_runs)
        if steer_reasoning or steer_content or steer_runs or steer_harness_runs:
            partial_chunks = make_generated_chunks(
                steer_reasoning,
                steer_content,
                started_at=now,
                finished_at=utc_now_iso(),
                finish_reason="STOP",
                python_runs=steer_runs or None,
                harness_runs=steer_harness_runs or None,
                steered=True,
            )
        return {
            "ok": True,
            "id": chat_id,
            "title": "",
            "revision": "",
            "ephemeral": True,
            "steerLabel": steer_label,
            "steerKind": "steer",
            "steerMeta": steer_meta or None,
            "partialChunks": partial_chunks,
        }
    try:
        raw = await run_in_threadpool(gas_store.load_raw, chat_id)
        chunked = raw.get("chunkedPrompt") if isinstance(raw.get("chunkedPrompt"), dict) else {}
        chunks = chunked.get("chunks") if isinstance(chunked.get("chunks"), list) else []
        now = utc_now_iso()
        chunks.append(
            {
                "role": "user",
                "text": text,
                "createTime": now,
                "tokenCount": count_tokens(text),
                # Компактная управляющая плашка: фронтенд рендерит её как
                # строчную строку «↳ Направление: …» вместо пузыря «Вы».
                "isSteer": True,
                "steerLabel": steer_label,
                "steerKind": "steer",
            }
        )
        chunked["chunks"] = chunks
        raw["chunkedPrompt"] = chunked
        doc = await run_in_threadpool(gas_store.save_document, chat_id, raw)
    except Exception as exc:
        raise HTTPException(500, f"Не удалось сохранить инструкцию: {exc}") from exc
    return {
        "ok": True,
        "id": doc["id"],
        "title": doc["title"],
        "revision": doc["revision"],
    }


@router.post("/{chat_id}/cancel")
async def cancel_chat(chat_id: str) -> dict[str, Any]:
    """Мгновенная остановка генерации по кнопке «Остановить»/«■ Завершить».

    Фронтенд шлёт этот POST параллельно с abort() SSE-соединения (keepalive),
    потому что обрыв сокета Uvicorn может дойти до генератора с задержкой.
    Здесь мы НЕ ждём ни моста ``_harness_cancel_bridge``, ни GC: сначала пишем
    STOP-маркер в сентинель окна живого лога (окно закрывается СРАЗУ, без
    Read-Host), затем выставляем cancel-флаг, ``harness_cancel_event`` и
    принудительно убиваем ВЕСЬ ДЕРЕВО процессов CLI-агента
    (``kill_process_tree``: CIM-обход потомков + ``taskkill /F /T``), если оно
    известно. Голый ``taskkill /F /T`` по корню мог промахнуться по
    репарентированному потомку — приватный сервер opencode переживал
    «Остановить» и продолжал жечь токены в LM Studio.

    Работает и БЕЗ активной генерации: после «⏸ Пауза» стрим уже завершился
    (done), но окно живого лога открыто — этот вызов закрывает его STOP-ом."""
    active = _ACTIVE_STREAMS.get(chat_id)
    win = _HARNESS_WINDOWS.get(chat_id)
    if active is None and win is None:
        # Генерации нет (или уже завершилась) — ответ ok, фронтенду нечего отменять.
        return {"ok": True, "active": False}
    window_closed = False
    if win is not None:
        # STOP-маркер ПЕРЕД убийством дерева: раннер в своём finally пишет код
        # возврата только при пустом сентинеле — окно гарантированно закроется
        # по STOP (сообщение + ~2 с), а не по legacy-коду с Read-Host.
        write_harness_sentinel(win.exit_file, f"STOP:{_sentinel_nonce()}")
        if win.steer_pid:
            # Дерево steering-запуска («Спросить» в паузе) убиваем наравне.
            await kill_process_tree(win.steer_pid)
            win.steer_pid = None
        _HARNESS_WINDOWS.pop(chat_id, None)
        window_closed = True
    killed = False
    if active is not None:
        active.cancel = True
        if active.harness_cancel_event is not None:
            active.harness_cancel_event.set()
        pid = active.harness_pid
        if pid:
            # Принудительная смерть дерева процессов харнеса — не дожидаясь, пока
            # stream_harness заметит cancel_event на своём цикле опроса.
            killed = await kill_process_tree(pid)
            active.harness_pid = None
        steer_pid = active.steer_pid
        if steer_pid:
            # Дерево steering-запуска («Вклиниться в агента») убивается наравне
            # с основным харнесом.
            steer_killed = await kill_process_tree(steer_pid)
            killed = killed or steer_killed
            active.steer_pid = None
    return {
        "ok": True,
        "active": active is not None,
        "killed": killed,
        "windowClosed": window_closed,
    }


# ---------------------------------------------------------------------------
# «Вклиниться в агента» (Harness Steering): продолжение сессии opencode
# вопросом mid-run или после остановки/таймаута. Ответ агента приходит SSE-
# потоком и живёт в состоянии карточки HarnessRunFrames (в чанк не пишется).
# ---------------------------------------------------------------------------


class HarnessSteerBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str
    # session_id opencode из карточки (событие harness_session / sessionId в
    # сохранённом harnessRuns); если не передан — берётся из активного стрима
    # или последняя сессия рабочей папки чата в БД opencode.
    sessionId: str | None = None


# Строгий формат sid: уходит аргументом в командную строку — только [A-Za-z0-9_].
_HARNESS_STEER_SID_RE = re.compile(r"^ses_[A-Za-z0-9]+$")
# Команда харнеса должна быть opencode-основанной: `-s <sid>` — его флаг.
_OPENCODE_RUN_CHECK_RE = re.compile(r"\bopencode\s+run\b", re.IGNORECASE)
# Строгая пометка уточняющего вопроса: во время Q&A агент отвечает кратко и НЕ
# трогает файлы, пока пользователь явно не даст команду продолжить.
STEER_QUESTION_MARKER = (
    "[Режим вопроса: ответь кратко только на вопрос пользователя, "
    "не изменяй и не создавай файлы, пока пользователь не даст команду продолжить]"
)


@router.post("/{chat_id}/harness-steer")
async def harness_steer(
    chat_id: str, payload: HarnessSteerBody, request: Request
) -> StreamingResponse:
    """«Вклиниться в агента»: вопрос в текущую сессию opencode.

    Порядок разрешения session_id: payload → активный стрим (событие
    ``harness_session`` во время запуска) → последняя сессия рабочей папки
    чата в БД opencode (после остановки/таймаута/перезагрузки страницы). Если
    основной харнес ещё работает, его дерево процессов убивается (cancel-флаг
    НЕ выставляется — основная генерация продолжит ReAct-цикл с ответом
    агента), затем в той же папке запускается ``opencode run -s <sid>``.

    Если окно живого лога чата в паузе («⏸») — режим «в тот же лог»: заголовок
    вопроса и вывод агента дописываются в ТОТ ЖЕ файл (весь диалог в одном
    окне), после завершения окно возвращается в состояние PAUSE (разделитель
    печатается заново). PID steering-процесса регистрируется в
    ``active_stream.steer_pid`` и ``_HarnessWindow.steer_pid`` — POST /cancel
    убивает и его."""
    text = str(payload.text or "").strip()
    if not text:
        raise HTTPException(400, "Пустой вопрос к агенту.")
    # Сырой текст вопроса — для заголовка в логе живого окна (режим «в тот же лог»).
    raw_question = text
    # Строгая пометка режима вопроса: агент отвечает кратко и не изменяет файлы,
    # пока пользователь явно не даст команду продолжить основную задачу.
    text = f"{STEER_QUESTION_MARKER}\n{text}"
    global_settings = load_settings()
    is_local = is_local_request(request)
    is_trusted = is_trusted_device(request, global_settings)
    if not (is_local or is_trusted):
        raise HTTPException(
            403,
            "Steering CLI-агента доступен только локальному ПК или доверенному устройству.",
        )
    try:
        command = resolve_harness_command(global_settings, "$prompt")
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not _OPENCODE_RUN_CHECK_RE.search(command):
        raise HTTPException(
            409, "Вклиниться можно только в сессию opencode (текущий пресет — не opencode)."
        )
    workspace = workspace_dir_for(chat_id)
    if workspace is None:
        raise HTTPException(409, "У чата нет рабочей папки CLI-агента.")

    active = _ACTIVE_STREAMS.get(chat_id)

    # 1) sid из payload (строгая валидация — уходит в аргументы командной строки).
    sid = ""
    candidate = str(payload.sessionId or "").strip()
    if candidate and _HARNESS_STEER_SID_RE.match(candidate):
        sid = candidate
    # 2) sid активного стрима (обнаружен во время запуска харнеса).
    if not sid and active is not None and active.harness_session_id:
        candidate = str(active.harness_session_id).strip()
        if _HARNESS_STEER_SID_RE.match(candidate):
            sid = candidate
    # 3) последняя сессия рабочей папки (агент уже завершился/остановлен).
    if not sid:
        found = await run_in_threadpool(find_opencode_session, workspace, 0.0)
        if found and _HARNESS_STEER_SID_RE.match(found):
            sid = found
    if not sid:
        raise HTTPException(
            409, "Сессия opencode не найдена — агент ещё не запускался в этой папке."
        )

    # Основной харнес ещё работает? Убиваем его дерево, чтобы два агента не
    # писали в одну папку одновременно. cancel-флаг НЕ выставляем: основная
    # генерация увидит завершение запуска и продолжит ReAct-цикл — ответ
    # steering-агента станет контекстом «продолжить основную задачу».
    if active is not None and active.harness_pid:
        await kill_process_tree(active.harness_pid)
        active.harness_pid = None

    # Режим «в тот же лог»: окно живого лога этого чата в паузе («⏸») — вопрос
    # и ответ агента дописываются в ТОТ ЖЕ файл (весь диалог в одном окне).
    # Строгая проверка сентинеля: частичная запись игнорируется (не append).
    win = _HARNESS_WINDOWS.get(chat_id)
    append_log: Path | None = None
    if (
        win is not None
        and win.paused
        and re.match(r"^PAUSE:\d+$", read_harness_sentinel(win.exit_file))
        and win.log_file.exists()
    ):
        append_log = win.log_file

    steer_settings = {**global_settings, "harnessShowTerminal": False}
    steer_cancel = asyncio.Event()

    def _note_steer_pid(pid: int) -> None:
        # /cancel убивает дерево steering-запуска из обоих реестров.
        if active is not None:
            active.steer_pid = pid
        if win is not None:
            win.steer_pid = pid

    async def event_stream():
        yield _sse({"type": "steer_start", "sessionId": sid})
        success = True
        try:
            async for line in stream_harness(
                text,
                workspace,
                is_local=is_local,
                is_trusted=is_trusted,
                cancel_event=steer_cancel,
                settings=steer_settings,
                process_callback=_note_steer_pid,
                extra_args=f"-s {sid}",
                append_log=append_log,
                # Сырой вопрос под заголовком «--- [Вопрос пользователя] ---»
                # в логе: в окне терминала виден сам вопрос (без пометки режима).
                steer_question=raw_question,
                # Уточняющий вопрос — всегда минимальный уровень мышления:
                # `opencode run --variant low` (краткий ответ, без долгих
                # рассуждений и без изменения файлов).
                thinking_level="LOW",
            ):
                yield _sse({"type": "steer_log", "line": line})
        except HarnessError as exc:
            success = False
            yield _sse({"type": "error", "message": str(exc)})
        except Exception as exc:  # noqa: BLE001 — сбой процесса не роняет поток
            success = False
            yield _sse({"type": "error", "message": f"Сбой steering-запуска: {exc}"})
        finally:
            steer_cancel.set()
            if active is not None and _ACTIVE_STREAMS.get(chat_id) is active:
                active.steer_pid = None
            if win is not None:
                win.steer_pid = None
                # Возврат окна в состояние паузы: СВЕЖИЙ nonce — tail-скрипт
                # печатает разделитель заново («ожидание вопроса…»). Если пока
                # шёл steering пользователь нажал «Завершить» (STOP) — не
                # перезаписываем: окно закрывается.
                if append_log is not None and win.paused:
                    current = read_harness_sentinel(win.exit_file)
                    if re.match(r"^PAUSE:\d+$", current):
                        write_harness_sentinel(
                            win.exit_file, f"PAUSE:{_sentinel_nonce()}"
                        )
        yield _sse({"type": "steer_done", "success": success, "sessionId": sid})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/{chat_id}/harness-pause")
async def harness_pause(chat_id: str) -> dict[str, Any]:
    """«⏸ Пауза» в панели «Вклиниться в агента»: мгновенно освобождает GPU.

    Убивает дерево процессов текущего харнеса (``kill_process_tree``) и мягко
    останавливает основную генерацию (``harness_cancel_event``): проверки
    ``cancel_event`` в ReAct-цикле (llm.py) выведут его БЕЗ повторной делегации
    агенту — стрим штатно завершится событием ``final``/``done``, карточка с
    ``session_id`` останется в чате. ВАЖНО: ``active.cancel`` НЕ выставляется —
    этот флаг уводит стрим в ветку «мягкого прерывания» (steer), где нет
    события ``done`` и карточка исчезает из живого UI.

    Окно живого лога переводится в состояние PAUSE (маркер ПЕРЕД убийством
    дерева): печатает жёлтый разделитель «ожидание вопроса…» и ПРОДОЛЖАЕТ
    стримить тот же лог — «Спросить» дописывает вопрос и ответ агента в этот
    же файл (весь диалог в одном окне). ``session_id`` остаётся активным:
    «Спросить» продолжит ту же сессию opencode через ``-s <sid>`` (панель
    вклинивания при этом НЕ закрывается).

    Кнопка «⏸ Пауза» доступна при ЛЮБОМ активном выполнении агента: убивается
    и дерево основного харнеса, и дерево steering-запуска («Спросить» во время
    ответа на вопрос) — GPU освобождается в обоих случаях."""
    active = _ACTIVE_STREAMS.get(chat_id)
    win = _HARNESS_WINDOWS.get(chat_id)
    if active is None and win is None:
        raise HTTPException(409, "Нет активного запуска CLI-агента.")
    # PAUSE-маркер ПЕРЕД убийством дерева: окно успевает увидеть его раньше
    # кода возврата раннера и не закрывается (раннер в finally пишет код
    # только при пустом сентинеле).
    if win is not None:
        write_harness_sentinel(win.exit_file, f"PAUSE:{_sentinel_nonce()}")
        win.paused = True
    killed = False
    if active is not None:
        # Мягкая остановка ReAct-цикла: llm.py выйдет из цикла на ближайшей
        # проверке cancel_event и НЕ будет делегировать агенту заново — GPU
        # свободен.
        if active.harness_cancel_event is not None:
            active.harness_cancel_event.set()
        pid = active.harness_pid
        if pid:
            killed = await kill_process_tree(pid)
            active.harness_pid = None
    # Дерево steering-запуска («Спросить» во время ответа агента): убиваем наравне,
    # чтобы «⏸ Пауза» работала и во время Q&A-ответа CLI-агента.
    steer_pids = {
        pid
        for pid in (
            active.steer_pid if active is not None else None,
            win.steer_pid if win is not None else None,
        )
        if pid
    }
    for pid in steer_pids:
        steer_killed = await kill_process_tree(pid)
        killed = killed or steer_killed
    if active is not None:
        active.steer_pid = None
    if win is not None:
        win.steer_pid = None
    # harness_session_id НЕ сбрасываем — sid остаётся активным для «Спросить».
    return {
        "ok": True,
        "killed": killed,
        "sessionId": active.harness_session_id if active is not None else None,
    }


# ---------------------------------------------------------------------------
# Этап 2 — Thinking Thread («Обсудить в мыслях»): второй режим перебивания.
# Мини-диалог живёт в необязательном поле ``thinkingThread`` последнего
# модельного чанка и не засоряет основную ленту чата. Ответы модели всегда
# в Блиц-режиме (см. generate_thread_answer в llm.py).
# ---------------------------------------------------------------------------


class ThinkingThreadBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str
    # Фикс гонки: клиент может передать накопленный частичный ответ стрима,
    # который ещё не успел сохраниться в JSON чата (поток отменён, буфер
    # сбрасывается). Бэкенд материализует его в чанк модели вместо 409.
    partialThinking: str = ""
    partialContent: str = ""
    # Инкогнито: presence поля = эфемерный путь. Полный чат приходит от фронта,
    # бэкенд ничего не читает и не пишет на диск, а возвращает обновлённый
    # массив chunks (материализованный partial + тред) целиком.
    chat: dict[str, Any] | None = None


def _last_thought_text(chunks: list[dict[str, Any]]) -> str:
    """Текст последнего сохранённого чанка мысли (isThought).

    Нужен для дедупликации <think> при паузе: если в последнем ходе модели уже
    сохранена мысль с таким же текстом, второй одинаковый чанк не пишется.
    """
    for chunk in reversed(chunks):
        if not isinstance(chunk, dict) or not chunk.get("isThought"):
            continue
        text = str(chunk.get("text") or "")
        if not text:
            text = "".join(
                str(part.get("text") or "")
                for part in chunk.get("parts") or []
                if isinstance(part, dict) and part.get("thought")
            )
        return text.strip()
    return ""


def _find_thread_chunk(chunks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Последний модельный чанк без isThought — носитель thinkingThread.

    Фикс паузы на фазе размышлений: если после последнего пользовательского
    сообщения сохранена только мысль (isThought: true), а обычного модельного
    чанка ещё нет, носителем становится сам чанк мысли — мини-обсуждение
    работает сразу после паузы, не дожидаясь основного ответа.
    """
    for chunk in reversed(chunks):
        if isinstance(chunk, dict) and chunk.get("role") == "model" and not chunk.get("isThought"):
            return chunk
    # Fallback: генерацию поставили на паузу во время размышлений — в JSON нет
    # ни одного модельного чанка без isThought. Ищем последний чанк мысли после
    # последнего пользовательского сообщения и используем его как носитель.
    last_user = -1
    for index, chunk in enumerate(chunks):
        if isinstance(chunk, dict) and chunk.get("role") == "user":
            last_user = index
    for chunk in reversed(chunks[last_user + 1:]):
        if isinstance(chunk, dict) and chunk.get("role") == "model" and chunk.get("isThought"):
            return chunk
    return None


async def _materialize_partial_model_chunk(
    chat_id: str,
    raw: dict[str, Any],
    reasoning: str,
    content: str,
    runs: list[dict[str, Any]] | None = None,
    persist: bool = True,
) -> list[dict[str, Any]] | None:
    """Фикс гонки: материализует буфер стрима в чанк модели на диске.

    Если в JSON чата ещё нет модельного ответа (отменённый стрим не успел
    сохранить частичный чанк), собираем чанки из накопленных <think>/контента
    и сохраняем документ. Возвращает обновлённый список чанков или None,
    если материализовать нечего (или носитель уже есть).

    ``persist=False`` — инкогнито-режим: чанки добавляются к переданному raw
    в памяти, но на диск ничего не пишется."""
    chunked = raw.get("chunkedPrompt") if isinstance(raw.get("chunkedPrompt"), dict) else {}
    chunks = chunked.get("chunks") if isinstance(chunked.get("chunks"), list) else []
    if _find_thread_chunk(chunks) is not None:
        return None
    reasoning = (reasoning or "").strip()
    content = _strip_python_blocks(content or "").strip()
    # Дедупликация: если в последнем ходе модели уже сохранена мысль с таким
    # же текстом, не пишем её второй раз (иначе получим МЫСЛЬ 1 + МЫСЛЬ 2).
    if reasoning and _last_thought_text(chunks) == reasoning:
        reasoning = ""
    if not reasoning and not content and not runs:
        return None
    now = utc_now_iso()
    partial_chunks = make_generated_chunks(
        reasoning,
        content,
        started_at=now,
        finished_at=now,
        finish_reason="STOP",
        python_runs=runs or None,
        steered=True,
    )
    # Накапливались только мысли — добавляем пустой контент-чанк: носителем
    # thinkingThread должен быть модельный чанк без isThought.
    if not any(
        isinstance(item, dict) and item.get("role") == "model" and not item.get("isThought")
        for item in partial_chunks
    ):
        partial_chunks.append(
            {
                "text": "",
                "role": "model",
                "finishReason": "STOP",
                "tokenCount": 0,
                "parts": [{"text": ""}],
                "createTime": now,
                "steered": True,
            }
        )
    chunked["chunks"] = chunks + partial_chunks
    raw["chunkedPrompt"] = chunked
    if persist:
        await run_in_threadpool(gas_store.save_document, chat_id, raw)
    return chunked["chunks"]


@router.post("/{chat_id}/thinking-thread")
async def thinking_thread(chat_id: str, payload: ThinkingThreadBody) -> dict[str, Any]:
    """Пауза основной генерации + блиц-ответ на вопрос мини-обсуждения.

    Если генерация активна — выставляет cancel-флаг и ждёт сохранения
    частичных мыслей/Python-шагов (как steer), затем генерирует ответ
    в Блиц-режиме и дописывает обмен в ``thinkingThread`` чанка.
    """
    text = payload.text.strip()
    if not text:
        raise HTTPException(400, "Пустой вопрос для мини-обсуждения")
    # Инкогнито: presence payload.chat = эфемерный путь — документ берём из
    # запроса, без чтения/записи на диск; в ответе возвращаем chunks целиком.
    ephemeral = payload.chat is not None
    active = _ACTIVE_STREAMS.get(chat_id)
    if active is not None:
        active.cancel = True
        try:
            await asyncio.wait_for(active.partial_done.wait(), timeout=30)
        except (asyncio.TimeoutError, TimeoutError):
            # Поток не успел сохраниться — обсуждаем текущее состояние чата.
            pass
    try:
        if ephemeral:
            incoming = payload.chat if isinstance(payload.chat, dict) else {}
            raw = copy.deepcopy({**gas_store.default_chat(load_settings()), **incoming})
            chunked0 = (
                raw.get("chunkedPrompt") if isinstance(raw.get("chunkedPrompt"), dict) else {}
            )
            if not isinstance(chunked0.get("chunks"), list):
                chunked0["chunks"] = []
            raw["chunkedPrompt"] = chunked0
            hydrate_temp_inline_attachments(raw)
        else:
            raw = await run_in_threadpool(gas_store.load_raw, chat_id)
        chunked = raw.get("chunkedPrompt") if isinstance(raw.get("chunkedPrompt"), dict) else {}
        chunks = chunked.get("chunks") if isinstance(chunked.get("chunks"), list) else []
        target = _find_thread_chunk(chunks)
        if target is None:
            # Фикс гонки: отменённый стрим ещё не успел сохранить частичный
            # ответ в JSON. Материализуем буфер (серверный или переданный
            # клиентом partialThinking/partialContent) в чанк модели.
            reasoning = "".join(active.buffer_reasoning) if active is not None else ""
            content = "".join(active.buffer_content) if active is not None else ""
            runs = list(active.buffer_runs) if active is not None else []
            if not reasoning.strip():
                reasoning = payload.partialThinking or ""
            if not content.strip():
                content = payload.partialContent or ""
            materialized = await _materialize_partial_model_chunk(
                chat_id, raw, reasoning, content, runs or None, persist=not ephemeral
            )
            if materialized is not None:
                chunks = materialized
                target = _find_thread_chunk(chunks)
        if target is None:
            raise HTTPException(409, "Пока нечего обсуждать: в чате нет ответа модели")
        settings = _merged_settings(raw)
        if not settings.model.strip():
            raise HTTPException(
                400, "Модель не выбрана. Укажите модель локального API в правой панели."
            )
        chat_name = None if ephemeral else _chat_name_or_none(chat_id)
        api_key = str(load_settings().get("apiKey") or "")
        # Контекст — полная история чата (включая частичный ответ модели);
        # вложения и URL-контекст в мини-обсуждение не тянем.
        context_raw = copy.copy(raw)
        messages = await run_in_threadpool(
            lambda: build_messages(
                context_raw,
                send_attachments=False,
                thinking_level="NONE",
                native_xhigh=False,
                url_context=False,
                chat_name=chat_name,
                chat_id=chat_id,
                debug={},
                verbosity=settings.responseVerbosity,
                clean_russian=settings.cleanRussian,
                diagnostic_mode=settings.diagnosticMode,
            )
        )
        messages.append({"role": "user", "content": text})
        answer = await generate_thread_answer(
            base_url=settings.baseUrl,
            api_key=api_key,
            model=settings.model,
            messages=messages,
        )
        if settings.cleanRussian:
            # Мини-обсуждение — ответ ассистента: та же программа́ет-страховка
            # «Чистого русского» (CJK и склейки), пишут в JSON чата.
            answer = normalize_clean_russian(answer)
        # Пока шёл блиц-ответ, поток мог успеть сохранить свой частичный чанк:
        # перечитываем JSON и цепляем тред к актуальному носителю ЗДЕСЬ, до
        # записи обмена, чтобы не перезаписать сохранение стрима устаревшей
        # копией чанков и не потерять вопрос/блиц-ответ.
        # Инкогнито: потока на диске нет — in-memory чанки уже актуальны.
        if not ephemeral:
            fresh = await run_in_threadpool(gas_store.load_raw, chat_id)
            fresh_chunked = (
                fresh.get("chunkedPrompt") if isinstance(fresh.get("chunkedPrompt"), dict) else {}
            )
            fresh_chunks = (
                fresh_chunked.get("chunks")
                if isinstance(fresh_chunked.get("chunks"), list)
                else []
            )
            fresh_target = _find_thread_chunk(fresh_chunks)
            if fresh_target is not None:
                raw = fresh
                chunked = fresh_chunked
                chunks = fresh_chunks
                target = fresh_target
        chunked["chunks"] = chunks
        raw["chunkedPrompt"] = chunked
        now = utc_now_iso()
        thread = target.get("thinkingThread")
        if not isinstance(thread, dict):
            thread = {"messages": []}
            target["thinkingThread"] = thread
        thread_messages = (
            thread.get("messages") if isinstance(thread.get("messages"), list) else []
        )
        thread_messages.append({"role": "user", "text": text, "createTime": now})
        thread_messages.append(
            {"role": "model", "text": answer, "createTime": utc_now_iso()}
        )
        thread["messages"] = thread_messages
        thread["updatedAt"] = utc_now_iso()
        thread["resumed"] = False
        if not ephemeral:
            doc = await run_in_threadpool(gas_store.save_document, chat_id, raw)
    except HTTPException:
        raise
    except LLMError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except Exception as exc:
        raise HTTPException(500, f"Не удалось сохранить мини-обсуждение: {exc}") from exc
    if ephemeral:
        # Инкогнито: отдаём обновлённый массив чанков (материализованный partial
        # + тред) — фронт заменит им chunks эфемерного документа.
        return {
            "ok": True,
            "id": chat_id,
            "revision": "",
            "thread": thread,
            "chunks": raw.get("chunkedPrompt", {}).get("chunks", []),
        }
    return {
        "ok": True,
        "id": doc["id"],
        "revision": doc["revision"],
        "thread": thread,
    }


@router.post("/{chat_id}/thinking-thread/pause")
async def pause_thinking_thread(chat_id: str) -> dict[str, Any]:
    """Мягкая пауза генерации при включении режима «Обсудить в мыслях».

    Выставляет cancel-флаг активной генерации и ждёт сохранения накопленных
    <think>/контента в JSON чата (как steer/thinking-thread). Если поток не успел
    сохраниться (например, прерван на этапе веб-поиска), материализуем его
    буфер в чанк модели — карточка ответа остаётся на экране, поток замирает,
    и пользователь может дочитать мысль и напечатать вопрос.
    """
    active = _ACTIVE_STREAMS.get(chat_id)
    if active is None:
        return {"ok": True, "paused": False}
    active.cancel = True
    try:
        await asyncio.wait_for(active.partial_done.wait(), timeout=30)
    except (asyncio.TimeoutError, TimeoutError):
        # Поток не успел сохраниться — материализуем буфер сами ниже.
        pass
    saved = False
    try:
        raw = await run_in_threadpool(gas_store.load_raw, chat_id)
        chunked = raw.get("chunkedPrompt") if isinstance(raw.get("chunkedPrompt"), dict) else {}
        chunks = chunked.get("chunks") if isinstance(chunked.get("chunks"), list) else []
        if _find_thread_chunk(chunks) is not None:
            # Поток уже успел сохранить частичный чанк — дубль не нужен.
            saved = True
        else:
            saved = (
                await _materialize_partial_model_chunk(
                    chat_id,
                    raw,
                    "".join(active.buffer_reasoning),
                    "".join(active.buffer_content),
                    list(active.buffer_runs) or None,
                )
                is not None
            )
    except Exception:
        # Пауза не должна падать: вопрос всё равно уйдёт с partial-буфером.
        saved = False
    if saved:
        # Буфер уже записан в JSON: steered-ветка стрима не должна перезаписывать
        # ту же мысль вторым одинаковым чанком (дедупликация «МЫСЛЬ 1 + МЫСЛЬ 2»).
        active.saved_thinking = "".join(active.buffer_reasoning).strip()
        active.pause_done.set()
    return {"ok": True, "paused": True}


@router.post("/{chat_id}/thinking-thread/resume")
async def resume_thinking_thread(chat_id: str) -> dict[str, Any]:
    """«▶ Продолжить основную задачу»: итог мини-обсуждения → user-чанк.

    Фронтенд затем возобновляет генерацию от последнего пользовательского
    сообщения (тот же путь, что и после steer): модель видит краткое резюме
    обсуждения и завершает исходный ответ.
    """
    try:
        raw = await run_in_threadpool(gas_store.load_raw, chat_id)
        chunked = raw.get("chunkedPrompt") if isinstance(raw.get("chunkedPrompt"), dict) else {}
        chunks = chunked.get("chunks") if isinstance(chunked.get("chunks"), list) else []
        target = _find_thread_chunk(chunks)
        thread = target.get("thinkingThread") if isinstance(target, dict) else None
        if not isinstance(thread, dict) or not thread.get("messages"):
            raise HTTPException(409, "Нет мини-обсуждения, которое можно продолжить")
        lines: list[str] = []
        for item in thread["messages"]:
            if not isinstance(item, dict):
                continue
            role = "Пользователь" if item.get("role") == "user" else "Модель"
            item_text = str(item.get("text") or "").strip()
            if item_text:
                lines.append(f"{role}: {item_text}")
        summary = (
            "Продолжи основную задачу, учитывая итоги мини-обсуждения в мыслях:\n"
            + "\n".join(lines)
        )
        now = utc_now_iso()
        chunks.append(
            {
                "role": "user",
                "text": summary,
                "createTime": now,
                "tokenCount": count_tokens(summary),
                # Компактная плашка «▶ Продолжено…»: полный промпт с итогами
                # обсуждения уходит только в запрос к модели, во фронтенде
                # рендерится строчная строка-разделитель вместо пузыря «Вы».
                "isSteer": True,
                "steerLabel": "Продолжено с учётом обсуждения в мыслях",
                "steerKind": "resume",
            }
        )
        thread["resumed"] = True
        thread["updatedAt"] = now
        chunked["chunks"] = chunks
        raw["chunkedPrompt"] = chunked
        doc = await run_in_threadpool(gas_store.save_document, chat_id, raw)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"Не удалось продолжить основную задачу: {exc}") from exc
    return {
        "ok": True,
        "id": doc["id"],
        "revision": doc["revision"],
        "startIndex": len(chunks),
    }
