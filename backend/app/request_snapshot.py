"""Compact snapshots of the exact request sent to the OpenAI-compatible model.

Snapshots live in ``backend/data/chat_meta/*.requests.json`` and never touch the
GAS chat JSON. Each snapshot is keyed by the response content chunk's
``createTime`` (the answer key), so the UI can open the inspector from any model
answer without adding custom fields to Google AI Studio files.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .config import CHAT_META_DIR
from .utils import atomic_write_json, sha1_hex

MAX_SNAPSHOTS_PER_CHAT = 60
MAX_BLOCK_TEXT_CHARS = 400_000

BLOCK_ORDER: tuple[tuple[str, str], ...] = (
    ("system", "System"),
    ("depth", "Depth Reminder"),
    ("search", "Web Search / Deep Research"),
    ("compaction", "Сжатие / Защита"),
    ("local_memory", "Память: сжатые сообщения чата"),
    ("global_memory", "Память: глобальный RAG"),
    ("url", "URL / YouTube"),
    ("history", "История диалога"),
)


def _snapshot_path(chat_name: str) -> Path:
    return CHAT_META_DIR / (sha1_hex(chat_name)[:24] + ".requests.json")


def _read_file(chat_name: str) -> dict[str, Any]:
    path = _snapshot_path(chat_name)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    requests = data.get("requests")
    return requests if isinstance(requests, dict) else {}


def _write_file(chat_name: str, requests: dict[str, Any]) -> None:
    if len(requests) > MAX_SNAPSHOTS_PER_CHAT:
        ordered = sorted(
            requests.items(),
            key=lambda item: str((item[1] or {}).get("createdAt") or ""),
        )
        requests = dict(ordered[-MAX_SNAPSHOTS_PER_CHAT:])
    atomic_write_json(
        _snapshot_path(chat_name),
        {"version": 1, "chat": chat_name, "requests": requests},
    )


def list_keys(chat_name: str) -> list[str]:
    requests = _read_file(chat_name)
    ordered = sorted(
        requests.items(),
        key=lambda item: str((item[1] or {}).get("createdAt") or ""),
        reverse=True,
    )
    return [str(key) for key, _ in ordered]


def load_snapshot(chat_name: str, answer_key: str) -> dict[str, Any] | None:
    snapshot = _read_file(chat_name).get(answer_key)
    return snapshot if isinstance(snapshot, dict) else None


def save_snapshot(chat_name: str, snapshot: dict[str, Any]) -> None:
    answer_key = str(snapshot.get("answerKey") or "").strip()
    if not chat_name or not answer_key:
        return
    requests = _read_file(chat_name)
    requests[answer_key] = snapshot
    _write_file(chat_name, requests)


def move_snapshots(old_name: str, new_name: str) -> None:
    """Переносит снимки при безопасном переименовании JSON-файла чата."""
    if not old_name or not new_name or old_name == new_name:
        return
    old_path = _snapshot_path(old_name)
    if not old_path.is_file():
        return
    old_requests = _read_file(old_name)
    if not old_requests:
        old_path.unlink(missing_ok=True)
        return
    merged = _read_file(new_name)
    merged.update(old_requests)
    _write_file(new_name, merged)
    old_path.unlink(missing_ok=True)


def _sanitize_message(message: Any) -> Any:
    """Убирает гигантские base64 data-URL из итогового массива сообщений."""
    if not isinstance(message, dict):
        return message
    result = copy.copy(message)
    content = message.get("content")
    if isinstance(content, list):
        parts: list[Any] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                parts.append(part)
                continue
            image_url = part.get("image_url")
            url = str((image_url or {}).get("url") or "") if isinstance(image_url, dict) else ""
            if url.startswith("data:"):
                size_kb = max(1, len(url) // 1024)
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"[изображение: base64, ~{size_kb} КБ]"},
                    }
                )
            else:
                parts.append(part)
        result["content"] = parts
    return result


def sanitize_messages(messages: list[dict[str, Any]]) -> list[Any]:
    return [_sanitize_message(message) for message in (messages or [])]


def _block_from_debug(key: str, label: str, debug: dict[str, Any]) -> dict[str, Any]:
    item = debug.get(key) if isinstance(debug, dict) else None
    item = item if isinstance(item, dict) else {}
    text = str(item.get("text") or "")
    if len(text) > MAX_BLOCK_TEXT_CHARS:
        text = text[:MAX_BLOCK_TEXT_CHARS] + "\n\n[…блок обрезан для компактности…]"
    tokens = int(item.get("tokens") or 0)
    chars = int(item.get("chars") if item.get("chars") is not None else len(text))
    return {
        "key": key,
        "label": label,
        "tokens": max(0, tokens),
        "chars": max(0, chars),
        "text": text,
    }


def build_snapshot(
    *,
    answer_key: str,
    chat_id: str,
    chat_title: str,
    model: str,
    started_at: str,
    finished_at: str,
    usage: dict[str, Any] | None,
    search: dict[str, Any] | None,
    debug: dict[str, Any] | None,
    messages: list[dict[str, Any]],
    trace_steps: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    debug_data = debug if isinstance(debug, dict) else {}
    blocks = [_block_from_debug(key, label, debug_data) for key, label in BLOCK_ORDER]
    total_tokens = sum(block["tokens"] for block in blocks)
    search_data = search if isinstance(search, dict) else {}
    return {
        "version": 1,
        "answerKey": answer_key,
        "chatId": chat_id,
        "chatTitle": chat_title,
        "model": model,
        "startedAt": started_at,
        "finishedAt": finished_at,
        "createdAt": finished_at,
        "usage": usage,
        "search": {
            "mode": str(search_data.get("mode") or "off"),
            "queries": [str(q) for q in (search_data.get("queries") or [])],
            "sources": search_data.get("sources") or [],
            "rounds": search_data.get("rounds") or [],
            "error": str(search_data.get("error") or ""),
        },
        "blocks": blocks,
        "totalTokens": total_tokens,
        "traceSteps": [step for step in (trace_steps or []) if isinstance(step, dict)],
        "messages": sanitize_messages(messages),
    }
