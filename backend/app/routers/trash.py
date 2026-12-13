"""Корзина удалённых чатов: список, восстановление, безвозвратное удаление.

Файлы в ``data/trash`` создаются ``gas_store.delete_chat`` в формате
``{имя чата} {UTC-штамп}`` (например ``Мой чат 2026-12-13T12-34-56-789Z``).
Все операции жёстко ограничены папкой корзины (защита от path traversal).
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from .. import gas_store
from ..config import CHAT_DIR, TRASH_DIR
from ..utils import is_within

router = APIRouter(prefix="/api/trash", tags=["trash"])

# Хвостовой штамп удаления: 2026-12-13T12-34-56-789Z (":" и "." → "-").
_STAMP_RE = re.compile(r" \d{4}-\d{2}-\d{2}T[\d\-]+Z$")


def _resolve_trash_file(filename: str) -> Path:
    """Безопасный путь к файлу внутри TRASH_DIR (без path traversal)."""
    name = (filename or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise HTTPException(400, "Некорректное имя файла корзины")
    if Path(name).name != name or name.startswith("."):
        raise HTTPException(400, "Некорректное имя файла корзины")
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    path = TRASH_DIR / name
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise HTTPException(400, f"Некорректный путь: {exc}") from exc
    if resolved.parent != TRASH_DIR.resolve() or not is_within(resolved, TRASH_DIR):
        raise HTTPException(400, "Файл вне папки корзины")
    if not resolved.is_file():
        raise HTTPException(404, f"Файл «{name}» не найден в корзине")
    return resolved


def _title_from_filename(name: str) -> str:
    """Имя чата без хвостового штампа удаления."""
    return _STAMP_RE.sub("", name) or name


def _message_count(path: Path) -> int | None:
    """Количество сообщений (user/model с содержимым) в JSON чата; None — если файл не JSON."""
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    chunks = data.get("chunkedPrompt")
    chunks = chunks.get("chunks") if isinstance(chunks, dict) else None
    if not isinstance(chunks, list):
        return None
    count = 0
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        if chunk.get("role") in ("user", "model") and str(chunk.get("text") or "").strip():
            count += 1
    return count


def _trash_item(path: Path) -> dict[str, Any]:
    stat = path.stat()
    deleted_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")
    return {
        "filename": path.name,
        "title": _title_from_filename(path.name),
        "deletedAt": deleted_at,
        "messageCount": _message_count(path),
        "size": stat.st_size,
    }


def _list_trash_files() -> list[Path]:
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    items: list[Path] = []
    for entry in TRASH_DIR.iterdir():
        try:
            if entry.is_file() and not entry.name.startswith("."):
                items.append(entry)
        except OSError:
            continue
    items.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return items


@router.get("")
def list_trash() -> dict[str, Any]:
    """Список удалённых чатов в корзине."""
    items = [_trash_item(path) for path in _list_trash_files()]
    return {"items": items, "count": len(items), "trashDir": str(TRASH_DIR)}


@router.post("/{filename}/restore")
def restore_trash_file(filename: str) -> dict[str, Any]:
    """Возвращает файл из корзины в основную папку чатов (без перезаписи)."""
    path = _resolve_trash_file(filename)
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    base = _title_from_filename(path.name)
    candidate = base
    counter = 2
    while (CHAT_DIR / candidate).exists():
        candidate = f"{base} ({counter})"
        counter += 1
    target = CHAT_DIR / candidate
    try:
        shutil.move(str(path), str(target))
    except OSError as exc:
        raise HTTPException(500, f"Не удалось восстановить чат: {exc}") from exc
    gas_store.invalidate_cache()
    return {"ok": True, "filename": target.name, "title": target.name}


@router.delete("/{filename}")
def delete_trash_file(filename: str) -> dict[str, Any]:
    """Безвозвратно удаляет один файл из корзины."""
    path = _resolve_trash_file(filename)
    try:
        path.unlink()
    except OSError as exc:
        raise HTTPException(500, f"Не удалось удалить файл: {exc}") from exc
    return {"ok": True, "deleted": filename}


@router.delete("")
def empty_trash() -> dict[str, Any]:
    """Полностью очищает папку корзины."""
    removed = 0
    for path in _list_trash_files():
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return {"ok": True, "removed": removed}
