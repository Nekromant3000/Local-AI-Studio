"""Библиотека именованных пресетов System Instructions.

Пресеты хранятся в ``data/system_presets.json`` (``id``/``title``/``text``/
``updatedAt``) и не попадают в JSON чатов GAS: при выборе пресета в чат пишется
только стандартное поле ``systemInstruction.text``.

Импорт из чатов (``POST /api/system/presets/import-from-chats``) — только
чтение: сканирует ``CHAT_DIR``, собирает уникальные непустые
``systemInstruction.text`` и добавляет те, которых ещё нет в библиотеке.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from .config import CHAT_DIR, DATA_DIR, ensure_dirs
from .utils import atomic_write_json, utc_now_iso

PRESETS_FILE = DATA_DIR / "system_presets.json"
MAX_TITLE_CHARS = 80
_lock = threading.Lock()

_WHITESPACE_RE = re.compile(r"\s+")
_MARKDOWN_PREFIX_RE = re.compile(r"^[\s#>*_`~\-–—]+")
_TITLE_EDGE_RE = re.compile(r"^[\s\"'«»„“”]+|[\s\"'«»„“”.,:;!?…\-–—]+$")
_YOU_LINE_RE = re.compile(r"^(ты|вы)\s*[—–-]", re.IGNORECASE)


def _clean_entry(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    text = str(raw.get("text") or "")
    title = str(raw.get("title") or "").strip()
    preset_id = str(raw.get("id") or "").strip()
    if not text.strip() and not title:
        return None
    if not preset_id:
        preset_id = uuid.uuid4().hex[:12]
    if not title:
        title = derive_title(text)
    return {
        "id": preset_id,
        "title": title[:MAX_TITLE_CHARS],
        "text": text,
        "updatedAt": str(raw.get("updatedAt") or utc_now_iso()),
    }


def _load_unlocked() -> list[dict[str, str]]:
    ensure_dirs()
    if not PRESETS_FILE.is_file():
        return []
    try:
        payload = json.loads(PRESETS_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return []
    entries = payload.get("presets") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return []
    presets: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for raw in entries:
        entry = _clean_entry(raw)
        if entry is None or entry["id"] in seen_ids:
            continue
        seen_ids.add(entry["id"])
        presets.append(entry)
    return presets


def _save_unlocked(presets: list[dict[str, str]]) -> None:
    atomic_write_json(PRESETS_FILE, {"presets": presets})


def load_presets() -> list[dict[str, str]]:
    with _lock:
        return _load_unlocked()


def _sort_presets(presets: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(presets, key=lambda item: (item.get("title") or "").casefold())


def _unique_title(base: str, used: set[str]) -> str:
    title = base[:MAX_TITLE_CHARS].strip() or "Без названия"
    candidate = title
    counter = 2
    while candidate.casefold() in used:
        suffix = f" ({counter})"
        candidate = title[: max(1, MAX_TITLE_CHARS - len(suffix))].rstrip() + suffix
        counter += 1
    used.add(candidate.casefold())
    return candidate


def save_preset(
    preset_id: str | None, title: str, text: str
) -> tuple[dict[str, str], list[dict[str, str]]]:
    """Создаёт или обновляет пресет; возвращает (пресет, весь список)."""
    clean_title = (title or "").strip()
    clean_text = str(text or "")
    with _lock:
        presets = _load_unlocked()
        target: dict[str, str] | None = None
        if preset_id:
            target = next((item for item in presets if item["id"] == preset_id), None)
        if target is None:
            target = {
                "id": preset_id or uuid.uuid4().hex[:12],
                "title": clean_title,
                "text": clean_text,
                "updatedAt": utc_now_iso(),
            }
            presets.append(target)
        target["title"] = clean_title
        target["text"] = clean_text
        target["updatedAt"] = utc_now_iso()
        _save_unlocked(presets)
        return dict(target), _sort_presets([dict(item) for item in presets])


def delete_preset(preset_id: str) -> tuple[bool, list[dict[str, str]]]:
    with _lock:
        presets = _load_unlocked()
        remaining = [item for item in presets if item["id"] != preset_id]
        deleted = len(remaining) != len(presets)
        if deleted:
            _save_unlocked(remaining)
        return deleted, _sort_presets([dict(item) for item in remaining])


def derive_title(text: str) -> str:
    """Понятное название пресета: строка «Ты — …» или первые 4–5 слов."""
    lines = [
        _MARKDOWN_PREFIX_RE.sub("", line).strip()
        for line in str(text or "").splitlines()
        if line.strip()
    ]
    lines = [line for line in lines if line]
    if not lines:
        return "Без названия"

    for line in lines[:3]:
        if not _YOU_LINE_RE.match(line):
            continue
        title = re.split(r"(?<=[.!?…])\s+", line, maxsplit=1)[0]
        title = _TITLE_EDGE_RE.sub("", _WHITESPACE_RE.sub(" ", title))
        if title:
            return title[:MAX_TITLE_CHARS]

    first = _TITLE_EDGE_RE.sub("", _WHITESPACE_RE.sub(" ", lines[0]))
    if not first:
        return "Без названия"
    words = first.split()
    title = " ".join(words[:5]) if len(words) > 5 else first
    title = _TITLE_EDGE_RE.sub("", title)
    if not title:
        return "Без названия"
    return title[:MAX_TITLE_CHARS]


def _iter_chat_system_texts() -> list[str]:
    """Все непустые systemInstruction.text из папки чатов (только чтение)."""
    if not CHAT_DIR.is_dir():
        return []
    texts: list[str] = []
    try:
        entries = list(os.scandir(CHAT_DIR))
    except OSError:
        return []
    for entry in entries:
        try:
            if not entry.is_file(follow_symlinks=False) or entry.name.startswith("."):
                continue
            with open(entry.path, "rb") as handle:
                head = handle.read(256).lstrip()
            if not head.startswith(b"{"):
                continue
            with open(entry.path, "r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        chunked = raw.get("chunkedPrompt")
        if not isinstance(chunked, dict) or not isinstance(chunked.get("chunks"), list):
            continue
        system = raw.get("systemInstruction")
        if not isinstance(system, dict):
            continue
        text = str(system.get("text") or "").strip()
        if text:
            texts.append(text)
    return texts


def import_presets_from_chats() -> tuple[int, list[dict[str, str]]]:
    """Добавляет отсутствующие по тексту пресеты из чатов; возвращает
    (сколько добавлено, полный список). Файлы чатов не изменяются."""
    found = _iter_chat_system_texts()
    with _lock:
        presets = _load_unlocked()
        existing_texts = {item["text"].strip() for item in presets if item["text"].strip()}
        used_titles = {item["title"].casefold() for item in presets}
        added = 0
        for text in found:
            key = text.strip()
            if not key or key in existing_texts:
                continue
            existing_texts.add(key)
            presets.append(
                {
                    "id": uuid.uuid4().hex[:12],
                    "title": _unique_title(derive_title(text), used_titles),
                    "text": text,
                    "updatedAt": utc_now_iso(),
                }
            )
            added += 1
        if added:
            _save_unlocked(presets)
        return added, _sort_presets([dict(item) for item in presets])
