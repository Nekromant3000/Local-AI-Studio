"""Шаг 6.3 — Query Expansion и автоматическая подтяжка памяти чатов.

* ``expand_queries`` — быстрый нестримовый вызов локальной LLM
  (``reasoning_effort: "none"``): вопрос пользователя превращается в 3–5
  смысловых поисковых ключа/синонима (при перечислении сущностей — по одному
  точечному запросу на каждую сущность). Если LLM недоступна — фолбэк
  ``[user_message]``, поиск всё равно работает.

* ``retrieve_chat_local_memory`` — запускается автоматически, когда в чате
  активно сжатие (``compacted_until_index > 0``): гарантирует индексацию чата
  в ``rag_store`` (``index_single_chat``) и ищет ТОЛЬКО среди сжатых старых
  сообщений этого же чата (``chat_id_filter=chat_id``,
  ``max_frame_index=compacted_until_index``, ``top_k=3``).

* ``retrieve_global_memory`` — вызывается только по явному флагу
  ``useGlobalMemory: true``: ищет по всем неисключённым чатам, кроме текущего
  (``top_k=6``). Результаты эфемерны — попадают только в текущий запрос модели
  и НИКОГДА не сохраняются в JSON-файл чата.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from . import rag_store
from .config import load_settings
from .llm import normalize_base_url

logger = logging.getLogger("local-ai-studio.memory-retriever")

EXPAND_SYSTEM_PROMPT = (
    "Ты — генератор поисковых ключей для локальной базы памяти чатов. По вопросу "
    "пользователя выдай 4 строки: 3 коротких смысловых поисковых ключа "
    "(2–6 слов, без вопросительных знаков) и 1 синонимичную переформулировку "
    "вопроса. Если вопрос содержит перечисление нескольких разных сущностей или "
    "деталей (например, БП, SSD, кулер, материнская плата), вместо общей фразы "
    "разбивай запросы по отдельным сущностям: до 5 точечных запросов, по одному "
    "на каждую сущность. Пиши на языке вопроса. Формат: по одному запросу на "
    "строку, без нумерации, без маркеров, без кавычек, без markdown и пояснений."
)

MAX_QUERIES = 5
MAX_QUERY_CHARS = 160
LOCAL_TOP_K = 3
GLOBAL_TOP_K = 6
GLOBAL_CANDIDATES = 10  # берём с запасом: из выдачи вырезается текущий чат

_QUERY_BULLET_RE = re.compile(r"^\s*(?:[-*•—–]|\d+[.)])\s+")
_QUERY_LABEL_RE = re.compile(r"^(?:запрос|query|ключ|синоним|поисковый)\s*[:\-—]\s*", re.IGNORECASE)


def _headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _parse_queries(answer: str) -> list[str]:
    """Разбирает ответ LLM в список поисковых ключей (по строке на ключ)."""
    queries: list[str] = []
    seen: set[str] = set()
    for line in (answer or "").splitlines():
        text = _QUERY_BULLET_RE.sub("", line.strip(), count=1)
        text = _QUERY_LABEL_RE.sub("", text).strip()
        text = text.strip("\"'«»“”`").strip()
        if not text:
            continue
        text = text[:MAX_QUERY_CHARS].strip()
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        queries.append(text)
        if len(queries) >= MAX_QUERIES:
            break
    return queries


async def expand_queries(user_message: str) -> list[str]:
    """Вопрос пользователя → 3–5 поисковых ключей (фолбэк: ``[user_message]``)."""
    question = (user_message or "").strip()
    if not question:
        return []
    settings = load_settings()
    model = str(settings.get("model") or "").strip()
    base_url = str(settings.get("baseUrl") or "").strip()
    if not model or not base_url:
        return [question]
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": EXPAND_SYSTEM_PROMPT},
            {"role": "user", "content": question[:2000]},
        ],
        "stream": False,
        "max_tokens": 120,
        "temperature": 0.1,
        "reasoning_effort": "none",
    }
    try:
        base = normalize_base_url(base_url)
        timeout = httpx.Timeout(15.0, connect=8.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{base}/chat/completions",
                headers=_headers(str(settings.get("apiKey") or "")),
                json=payload,
            )
        if response.status_code >= 400:
            logger.warning("Query Expansion: API вернул %s", response.status_code)
            return [question]
        data = response.json()
        choices = data.get("choices") if isinstance(data, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else {}
        content = str((choice.get("message") or {}).get("content") or "")
    except Exception as exc:  # noqa: BLE001 — расширение запроса не должно ломать генерацию
        logger.warning("Query Expansion недоступна (%s) — фолбэк на исходный вопрос", exc)
        return [question]
    queries = _parse_queries(content)
    if not queries:
        return [question]
    return queries


async def retrieve_chat_local_memory(
    chat_id: str, user_message: str, compacted_until_index: int
) -> dict[str, Any]:
    """Авто-поиск по СЖАТЫМ старым сообщениям этого же чата (Шаг 6.3).

    Работает только при активном сжатии (``compacted_until_index > 0``):
    граница сжатия = ``max_frame_index``, чат-фильтр = текущий чат, top_k=3.
    """
    question = (user_message or "").strip()
    try:
        boundary = int(compacted_until_index or 0)
    except (TypeError, ValueError):
        boundary = 0
    info: dict[str, Any] = {"queries": [], "results": [], "indexed": None, "error": ""}
    if not chat_id or not question or boundary <= 0:
        return info

    try:
        info["indexed"] = await asyncio.to_thread(rag_store.index_single_chat, chat_id)
    except Exception as exc:  # noqa: BLE001 — без индекса просто нечего искать
        info["error"] = f"Индексация чата не удалась: {exc}"
        logger.warning("index_single_chat(%s) failed: %s", chat_id, exc)
        return info

    info["queries"] = await expand_queries(question)
    if not info["queries"]:
        return info
    try:
        info["results"] = await asyncio.to_thread(
            lambda: rag_store.hybrid_search(
                info["queries"],
                chat_id_filter=chat_id,
                max_frame_index=boundary,
                top_k=LOCAL_TOP_K,
            )
        )
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"Поиск по памяти чата не удался: {exc}"
        logger.warning("local hybrid_search(%s) failed: %s", chat_id, exc)
    return info


async def retrieve_global_memory(user_message: str, current_chat_id: str) -> dict[str, Any]:
    """Поиск по всем неисключённым чатам (кроме текущего) — только по флагу
    ``useGlobalMemory: true``. Выдача эфемерна: в JSON чата не сохраняется."""
    question = (user_message or "").strip()
    info: dict[str, Any] = {"queries": [], "results": [], "error": ""}
    if not question:
        return info
    info["queries"] = await expand_queries(question)
    if not info["queries"]:
        return info
    try:
        found = await asyncio.to_thread(
            lambda: rag_store.hybrid_search(info["queries"], top_k=GLOBAL_CANDIDATES)
        )
        info["results"] = [
            item for item in found if str(item.get("chatId") or "") != current_chat_id
        ][:GLOBAL_TOP_K]
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"Глобальный поиск по памяти не удался: {exc}"
        logger.warning("global hybrid_search failed: %s", exc)
    return info
