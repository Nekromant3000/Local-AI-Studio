"""Token counting with tiktoken and a deterministic fallback.

Также здесь живёт ``plan_chat_context`` — единый «план» контекста чата для LLM:
сколько токенов в сыром архиве и сколько реально уйдёт в модель с учётом
сжатия ``<session_summary>`` или защитного среза середины (Шаг 6.1А-2).
Функция чистая: ей передают уже прочитанный ``raw`` чата и запись сжатия —
никаких файловых чтений и импортов ``compaction_service`` (цикла импортов нет).
"""

from __future__ import annotations

import math
import threading
from functools import lru_cache
from typing import Any

from .attachments import ATTACHMENT_SLOTS

IMAGE_TOKEN_ESTIMATE = 1101
FILE_TOKEN_ESTIMATE = 500
# Кадры YouTube (~768 px JPEG) в мультимодальном контексте — лёгкая оценка.
FRAME_TOKEN_ESTIMATE = 260

# --- Защита огромных архивных чатов (500k–900k токенов), Шаг 6.1А-2 ---
# Если записи сжатия нет, а сырая история больше этого порога, llm.py делает
# защитный срез середины: Якорь + закреплённые/документные + Горячий хвост.
ARCHIVE_GUARD_TOKEN_LIMIT = 85_000
ARCHIVE_GUARD_TAIL_TOKENS = 18_000
# Якорь начала — первые N реальных сообщений, никогда не вырезаются.
ANCHOR_MESSAGES = 2

_IMAGE_SLOTS = ("inlineImage", "driveImage")
_DOC_SLOTS = ("inlineFile", "driveDocument")

_encoding: Any = None
_encoding_lock = threading.Lock()
_encoding_failed = False


def _get_encoding() -> Any:
    global _encoding, _encoding_failed
    if _encoding is not None or _encoding_failed:
        return _encoding
    with _encoding_lock:
        if _encoding is not None or _encoding_failed:
            return _encoding
        try:
            import tiktoken

            _encoding = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _encoding = None
            _encoding_failed = True
    return _encoding


@lru_cache(maxsize=1024)
def _count_cached(text: str) -> int:
    if not text:
        return 0
    encoding = _get_encoding()
    if encoding is not None:
        try:
            return len(encoding.encode(text, disallowed_special=()))
        except Exception:
            pass
    return max(1, math.ceil(len(text) / 4))


def count_tokens(text: str | None) -> int:
    return _count_cached(text or "")


def count_request(
    texts: list[str] | None = None,
    system: str | None = None,
    image_count: int = 0,
    file_count: int = 0,
    thought_texts: list[str] | None = None,
    attachment_text_tokens: int = 0,
    url_tokens: int = 0,
    urls: list[dict[str, Any]] | None = None,
    youtube_tokens: int = 0,
    youtube_items: list[dict[str, Any]] | None = None,
    frame_tokens: int = 0,
    frame_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    system_tokens = count_tokens(system)
    message_tokens = sum(count_tokens(text) for text in (texts or []))
    thought_tokens = sum(count_tokens(text) for text in (thought_texts or []))
    images = max(0, int(image_count)) * IMAGE_TOKEN_ESTIMATE
    files = max(0, int(file_count)) * FILE_TOKEN_ESTIMATE
    text_files = max(0, int(attachment_text_tokens))
    urls_total = max(0, int(url_tokens))
    youtube_total = max(0, int(youtube_tokens))
    frames_total = max(0, int(frame_tokens))
    total = (
        system_tokens
        + message_tokens
        + images
        + files
        + text_files
        + urls_total
        + youtube_total
        + frames_total
    )
    return {
        "total": total,
        "system": system_tokens,
        "messages": message_tokens,
        "attachments": images + files + text_files + frames_total,
        "images": images,
        "files": files,
        "attachmentText": text_files,
        "urls": urls_total,
        "urlItems": urls or [],
        "youtube": youtube_total,
        "youtubeItems": youtube_items or [],
        "frames": frames_total,
        "frameItems": frame_items or [],
        "thoughts": thought_tokens,
        "approximate": True,
        "tokenizer": "cl100k_base" if _get_encoding() is not None else "chars/4",
    }


# ---------------------------------------------------------------------------
# Раздельный подсчёт: архив чата на диске vs активный контекст в модель
# ---------------------------------------------------------------------------


def _chunk_is_thought(chunk: dict[str, Any]) -> bool:
    if chunk.get("isThought"):
        return True
    parts = chunk.get("parts")
    return bool(parts) and isinstance(parts, list) and all(
        isinstance(part, dict) and part.get("thought") for part in parts
    )


def _chunk_has_content(chunk: dict[str, Any]) -> bool:
    if str(chunk.get("text") or "").strip():
        return True
    return any(isinstance(chunk.get(slot), dict) for slot in ATTACHMENT_SLOTS)


def _iter_real_message_indices(chunks: list[Any]) -> list[int]:
    """Индексы реальных сообщений user/model (без мыслей модели и пустышек)."""
    result: list[int] = []
    for index, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            continue
        if chunk.get("role") not in ("user", "model"):
            continue
        if _chunk_is_thought(chunk):
            continue
        if not _chunk_has_content(chunk):
            continue
        result.append(index)
    return result


def _chunk_context_tokens(chunk: dict[str, Any]) -> int:
    """Оценка токенов одного чанка в контексте модели: текст + вложения."""
    tokens = count_tokens(str(chunk.get("text") or ""))
    for slot in ATTACHMENT_SLOTS:
        if not isinstance(chunk.get(slot), dict):
            continue
        if slot in _IMAGE_SLOTS:
            tokens += IMAGE_TOKEN_ESTIMATE
        elif slot in _DOC_SLOTS:
            tokens += FILE_TOKEN_ESTIMATE
    return tokens


def build_session_summary_block(record: dict[str, Any] | None) -> str:
    """Компактный блок ``<session_summary>`` из записи сжатия ('' если нечего вставлять)."""
    if not isinstance(record, dict) or not record.get("exists"):
        return ""
    summary = str(record.get("summary") or "").strip()
    agreements = [
        str(item).strip()
        for item in (record.get("agreements") if isinstance(record.get("agreements"), list) else [])
        if str(item).strip()
    ]
    style = str(record.get("styleAndRules") or "").strip()
    if not summary and not agreements and not style:
        return ""
    lines = ["<session_summary>", "Ниже — сжатое содержание ранней части этого диалога."]
    if summary:
        lines += ["", "КРАТКОЕ СОДЕРЖАНИЕ СЖАТОЙ СЕРЕДИНЫ:", summary]
    if agreements:
        lines += ["", "ДОГОВОРЁННОСТИ, ЦИФРЫ И ПРАВИЛА (несгораемые):"]
        lines += [f"- {item}" for item in agreements]
    if style:
        lines += ["", "СТИЛЬ АВТОРА И ТОЧНЫЕ ТРЕБОВАНИЯ (несгораемые):", style]
    lines.append("</session_summary>")
    return "\n".join(lines)


def plan_chat_context(
    raw: dict[str, Any], compaction: dict[str, Any] | None = None
) -> dict[str, Any]:
    """План контекста чата для LLM: что оставить и сколько токенов уйдёт в модель.

    * ``mode == "compacted"`` — есть запись сжатия: Якорь (первые 2 сообщения)
      + все закреплённые + блок ``<session_summary>`` + сообщения после
      ``compactedUntilIndex`` (Горячий хвост).
    * ``mode == "guard"`` — сжатия нет, но история > ``ARCHIVE_GUARD_TOKEN_LIMIT``:
      защитный срез середины (Якорь + закреплённые/документные + хвост
      ~``ARCHIVE_GUARD_TAIL_TOKENS`` токенов), чтобы не переполнить окно модели.
    * ``mode == "full"`` — ничего не вырезается, ``keepIndices is None``.
    """
    chunks = raw.get("chunkedPrompt", {}).get("chunks") or []
    system = raw.get("systemInstruction") if isinstance(raw.get("systemInstruction"), dict) else {}
    system_tokens = count_tokens(str(system.get("text") or ""))

    # Архив: полный объём всего сырого файла чата (мысли и вложения тоже).
    archive_tokens = system_tokens
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        archive_tokens += count_tokens(str(chunk.get("text") or ""))
        for slot in ATTACHMENT_SLOTS:
            if not isinstance(chunk.get(slot), dict):
                continue
            if slot in _IMAGE_SLOTS:
                archive_tokens += IMAGE_TOKEN_ESTIMATE
            elif slot in _DOC_SLOTS:
                archive_tokens += FILE_TOKEN_ESTIMATE

    real = _iter_real_message_indices(chunks)
    chunk_tokens = {index: _chunk_context_tokens(chunks[index]) for index in real}
    history_tokens = sum(chunk_tokens.values())

    pinned: set[int] = set()
    if isinstance(compaction, dict):
        for item in compaction.get("pinnedIndices") or []:
            try:
                pinned.add(int(item))
            except (TypeError, ValueError):
                continue
    exists = isinstance(compaction, dict) and bool(compaction.get("exists"))

    mode = "full"
    keep: set[int] | None = None
    summary_block = ""
    if exists and real:
        keep = set(real[:ANCHOR_MESSAGES])
        keep.update(index for index in real if index in pinned)
        compacted_until = int(compaction.get("compactedUntilIndex") or 0)
        keep.update(index for index in real if index > compacted_until)
        summary_block = build_session_summary_block(compaction)
        mode = "compacted"
    elif history_tokens > ARCHIVE_GUARD_TOKEN_LIMIT and real:
        keep = set(real[:ANCHOR_MESSAGES])
        # Закреплённые и документные сообщения переживают защитный срез.
        keep.update(
            index
            for index in real
            if index in pinned
            or any(isinstance(chunks[index].get(slot), dict) for slot in _DOC_SLOTS)
        )
        tail_budget = ARCHIVE_GUARD_TAIL_TOKENS
        for index in reversed(real):
            if index in keep:
                continue
            tokens = chunk_tokens[index]
            if tail_budget <= 0:
                break
            keep.add(index)
            tail_budget -= tokens
        mode = "guard"

    dropped = [index for index in real if keep is not None and index not in keep]
    dropped_tokens = sum(chunk_tokens[index] for index in dropped)
    summary_tokens = count_tokens(summary_block)
    active_tokens = system_tokens + summary_tokens
    active_tokens += history_tokens if keep is None else sum(chunk_tokens[i] for i in keep)

    return {
        "mode": mode,
        "archiveTokens": archive_tokens,
        "activeTokens": active_tokens,
        "historyTokens": history_tokens,
        "isCompacted": exists,
        "pinnedCount": len(pinned),
        "keepIndices": keep,
        "droppedIndices": dropped,
        "droppedCount": len(dropped),
        "droppedTokens": dropped_tokens,
        "savedTokens": max(0, dropped_tokens - summary_tokens),
        "summaryBlock": summary_block,
        "summaryTokens": summary_tokens,
    }
