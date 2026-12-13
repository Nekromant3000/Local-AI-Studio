"""Веб-проводник по папкам ПК и загрузка файлов с телефона / ноутбука.

Заменяет десктопное окно tkinter (``/api/system/pick-folder``) для выбора
рабочей папки: фронтенд рисует модальный проводник через GET /api/fs/browse,
а кнопка «Загрузить файлы с устройства» использует POST /api/fs/upload
(в привязанную рабочую папку чата или временную папку сессии).
"""

from __future__ import annotations

import string
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, UploadFile
from starlette.concurrency import run_in_threadpool

from ..config import UPLOAD_DIR

router = APIRouter(prefix="/api/fs", tags=["fs"])

# Временная папка сессии для загрузок без привязанной рабочей папки.
FS_UPLOAD_DIR = UPLOAD_DIR / "fs_uploads"

# Быстрые переходы в корне проводника (существующие папки пользователя).
QUICK_FOLDERS = (
    ("Документы", "Documents"),
    ("Рабочий стол", "Desktop"),
    ("Загрузки", "Downloads"),
)

MAX_ENTRIES = 500


def _list_drives() -> list[dict[str, Any]]:
    """Список логических дисков ПК (существующие корни A:–Z:)."""
    drives: list[dict[str, Any]] = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        try:
            if root.exists():
                drives.append({"name": f"{letter}:\\", "path": str(root), "isDir": True})
        except OSError:
            continue
    return drives


def _quick_entries() -> list[dict[str, Any]]:
    home = Path.home()
    entries: list[dict[str, Any]] = []
    entries.append({"name": f"Домашняя папка ({home.name})", "path": str(home), "isDir": True})
    for label, sub in QUICK_FOLDERS:
        candidate = home / sub
        try:
            if candidate.is_dir():
                entries.append({"name": label, "path": str(candidate), "isDir": True})
        except OSError:
            continue
    return entries


def _browse(path: str | None) -> dict[str, Any]:
    """Содержимое папки: в корне — диски и быстрые папки, иначе — подпапки."""
    if not path or not str(path).strip():
        return {
            "path": "",
            "parent": None,
            "isRoot": True,
            "entries": _list_drives() + _quick_entries(),
        }
    target = Path(str(path).strip())
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise HTTPException(400, f"Некорректный путь: {exc}") from exc
    if not resolved.is_dir():
        raise HTTPException(404, f"Папка не существует: {resolved}")

    entries: list[dict[str, Any]] = []
    try:
        children = sorted(resolved.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
    except PermissionError:
        raise HTTPException(403, f"Нет доступа к папке: {resolved}") from None
    except OSError as exc:
        raise HTTPException(400, f"Не удалось прочитать папку: {exc}") from exc

    for child in children[:MAX_ENTRIES]:
        try:
            if child.is_dir():
                entries.append({"name": child.name, "path": str(child), "isDir": True})
        except OSError:
            continue
    return {
        "path": str(resolved),
        "parent": str(resolved.parent) if resolved.parent != resolved else None,
        "isRoot": False,
        "entries": entries,
    }


@router.get("/browse")
async def browse(path: str | None = Query(default=None)) -> dict[str, Any]:
    """Список дисков и подпапок: без path — корни (диски + быстрые папки),
    с path — содержимое папки."""
    return await run_in_threadpool(_browse, path)


def _safe_filename(name: str) -> str:
    """Имя файла без путей и служебных символов (защита от path traversal)."""
    base = Path(str(name or "").replace("\\", "/")).name.strip()
    base = base.replace("\x00", "").strip()
    if not base or base in (".", ".."):
        base = "file"
    return base[:180]


@router.post("/upload")
async def upload_files(
    files: list[UploadFile],
    dir: str | None = Query(default=None, description="Целевая папка (рабочая папка чата)"),
) -> dict[str, Any]:
    """Загрузка файлов с телефона / ноутбука: в указанную папку (если она
    существует) или во временную папку сессии data/uploads/fs_uploads."""
    target_dir = FS_UPLOAD_DIR
    if dir and str(dir).strip():
        candidate = Path(str(dir).strip())
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise HTTPException(400, f"Некорректный путь: {exc}") from exc
        if not resolved.is_dir():
            raise HTTPException(400, f"Папка не существует: {resolved}")
        target_dir = resolved
    else:
        target_dir.mkdir(parents=True, exist_ok=True)

    saved: list[dict[str, Any]] = []
    for upload in files:
        name = _safe_filename(upload.filename or "file")
        destination = target_dir / name
        # Коллизия имён: добавляем метку времени перед расширением.
        if destination.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            destination = target_dir / f"{destination.stem}-{stamp}{destination.suffix}"
        size = 0
        try:
            with destination.open("wb") as handle:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    handle.write(chunk)
        except OSError as exc:
            raise HTTPException(500, f"Не удалось сохранить «{name}»: {exc}") from exc
        saved.append({"name": destination.name, "path": str(destination), "size": size})
    return {"ok": True, "dir": str(target_dir), "saved": saved}