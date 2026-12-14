"""Веб-проводник по папкам ПК и загрузка файлов с телефона / ноутбука.

Заменяет десктопное окно tkinter (``/api/system/pick-folder``) для выбора
рабочей папки: фронтенд рисует модальный проводник через GET /api/fs/browse,
а кнопка «Загрузить файлы с устройства» использует POST /api/fs/upload
(в привязанную рабочую папку чата или временную папку сессии).
"""

from __future__ import annotations

import io
import re
import shutil
import string
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from ..config import REMOTE_WORKSPACES_DIR, UPLOAD_DIR
from ..harness_runner import is_protected_workspace
from ..python_executor import (
    WorkspaceError,
    save_workspace_meta,
    workspace_dir_for,
)
from .auth import auth_state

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


class MkdirBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    path: str = ""
    name: str = ""


def _mkdir(parent_path: str, name: str) -> dict[str, Any]:
    """Создаёт подпапку ``name`` внутри открытой директории ``parent_path``.

    Проверки: имя без путей/служебных символов, родительская папка существует
    и не лежит в защищённых корнях (оригинальные чаты Google AI Studio не
    трогаем никогда)."""
    base = Path(str(parent_path or "").strip())
    if not str(base):
        raise HTTPException(400, "Не указана директория для создания папки")
    try:
        resolved_parent = base.resolve()
    except OSError as exc:
        raise HTTPException(400, f"Некорректный путь: {exc}") from exc
    if not resolved_parent.is_dir():
        raise HTTPException(404, f"Папка не существует: {resolved_parent}")
    if is_protected_workspace(resolved_parent):
        raise HTTPException(
            403,
            "Запрещено создавать папки в оригинальных чатах Google AI Studio",
        )
    folder = _safe_filename(name)
    if not folder:
        raise HTTPException(400, "Некорректное имя папки")
    target = resolved_parent / folder
    try:
        target.mkdir(exist_ok=False)
    except FileExistsError:
        raise HTTPException(409, f"Папка «{folder}» уже существует") from None
    except PermissionError:
        raise HTTPException(403, f"Нет прав на создание папки: {target}") from None
    except OSError as exc:
        raise HTTPException(400, f"Не удалось создать папку: {exc}") from exc
    return {"ok": True, "path": str(target), "name": target.name}


@router.post("/mkdir")
async def mkdir(payload: MkdirBody) -> dict[str, Any]:
    """Создание подпапки внутри текущей открытой директории веб-проводника."""
    return await run_in_threadpool(_mkdir, payload.path, payload.name)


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


# ─────────────────────────────────────────────────────────────────────────────
# Удалённые рабочие папки: клиент (телефон / ноутбук) загружает целую папку
# с устройства, бэкенд раскладывает её в изолированный каталог
# data/remote_workspaces/<метка времени>_<имя>/ и привязывает к чату как
# рабочую папку. Оригинальные чаты Google AI Studio не трогаем никогда.
# ─────────────────────────────────────────────────────────────────────────────

# Папки, которые никогда не сохраняем/не упаковываем (мусор зависимостей).
EXCLUDED_DIR_NAMES = {"node_modules", ".venv", "venv", ".git", "__pycache__", ".las_backup"}

MAX_REMOTE_WORKSPACE_FILES = 2000
MAX_REMOTE_WORKSPACE_FILE_BYTES = 100 * 1024 * 1024


def _safe_relative_path(raw: str) -> PurePosixPath | None:
    """Безопасный относительный путь файла внутри рабочей папки.

    Нормализуем ``\\`` → ``/``, выкидываем ``..`` и абсолютные префиксы,
    отбрасываем файлы внутри исключённых папок (node_modules и т.п.).
    """
    text = str(raw or "").replace("\\", "/").lstrip("/")
    if not text:
        return None
    parts: list[str] = []
    for part in PurePosixPath(text).parts:
        if part in ("", ".", ".."):
            continue
        if part in EXCLUDED_DIR_NAMES:
            return None
        parts.append(part)
    if not parts:
        return None
    return PurePosixPath(*parts)


def _unique_remote_dir(name: str) -> Path:
    """Изолированный каталог ``<метка времени>_<безопасное имя>``."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    safe_name = re.sub(r"[^\w\-\.]+", "_", str(name or "").strip(), flags=re.ASCII)
    safe_name = safe_name.strip("._") or "workspace"
    base = REMOTE_WORKSPACES_DIR / f"{stamp}_{safe_name[:80]}"
    candidate = base
    counter = 2
    while candidate.exists():
        candidate = REMOTE_WORKSPACES_DIR / f"{stamp}_{safe_name[:80]}-{counter}"
        counter += 1
    return candidate


@router.post("/upload-workspace")
async def upload_workspace(
    request: Request,
    chatId: str = Form(...),
    name: str = Form(default=""),
    files: list[UploadFile] = File(...),
    relativePaths: list[str] = Form(default=[]),
) -> dict[str, Any]:
    """Загрузка папки с устройства: файлы с относительными путями раскладываются
    в изолированный каталог data/remote_workspaces/ и привязываются к чату."""
    state = auth_state(request)
    if not state["authenticated"]:
        raise HTTPException(401, "Нужен PIN сетевого доступа")
    if not files:
        raise HTTPException(400, "Не передано ни одного файла")
    if len(files) > MAX_REMOTE_WORKSPACE_FILES:
        raise HTTPException(400, f"Слишком много файлов (максимум {MAX_REMOTE_WORKSPACE_FILES})")

    target_dir = await run_in_threadpool(_unique_remote_dir, name)
    await run_in_threadpool(target_dir.mkdir, parents=True)

    saved_count = 0
    total_size = 0
    used_names: set[str] = set()
    for index, upload in enumerate(files):
        raw_rel = relativePaths[index] if index < len(relativePaths) else ""
        rel = _safe_relative_path(raw_rel or (upload.filename or f"file_{index}"))
        if rel is None:
            continue  # путь уходит в исключённую папку или некорректен — пропускаем
        destination = target_dir.joinpath(*rel.parts)
        # Коллизия имён в одной загрузке: добавляем счётчик перед расширением.
        key = str(destination).lower()
        if key in used_names or destination.exists():
            destination = destination.with_name(
                f"{destination.stem}-{index}{destination.suffix}"
            )
        used_names.add(str(destination).lower())
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            size = 0
            with destination.open("wb") as handle:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_REMOTE_WORKSPACE_FILE_BYTES:
                        handle.close()
                        destination.unlink(missing_ok=True)
                        raise HTTPException(
                            400,
                            f"Файл «{rel}» больше {MAX_REMOTE_WORKSPACE_FILE_BYTES // (1024 * 1024)} МБ",
                        )
                    handle.write(chunk)
        except OSError as exc:
            raise HTTPException(500, f"Не удалось сохранить «{rel}»: {exc}") from exc
        saved_count += 1
        total_size += size

    if saved_count == 0:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise HTTPException(400, "Не сохранено ни одного файла (все пути отклонены)")

    # Привязка загруженной папки к чату как рабочей.
    try:
        await run_in_threadpool(save_workspace_meta, chatId, target_dir)
    except WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc

    return {
        "ok": True,
        "path": str(target_dir),
        "fileCount": saved_count,
        "size": total_size,
    }


@router.get("/download-workspace")
async def download_workspace(
    request: Request,
    chatId: str = Query(...),
) -> Response:
    """ZIP-архив текущей рабочей папки чата (без node_modules/.venv/.git/
    __pycache__/.las_backup) для скачивания на устройство."""
    state = auth_state(request)
    if not state["authenticated"]:
        raise HTTPException(401, "Нужен PIN сетевого доступа")
    workspace = await run_in_threadpool(workspace_dir_for, chatId)
    if workspace is None:
        raise HTTPException(404, "У чата нет привязанной рабочей папки")

    def _build_zip() -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in workspace.rglob("*"):
                if not path.is_file():
                    continue
                if any(part in EXCLUDED_DIR_NAMES for part in path.relative_to(workspace).parts):
                    continue
                try:
                    archive.write(path, arcname=str(path.relative_to(workspace)))
                except OSError:
                    continue
        return buffer.getvalue()

    data = await run_in_threadpool(_build_zip)
    filename = f"workspace-{chatId}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Accel-Buffering": "no",
    }
    return Response(content=data, media_type="application/zip", headers=headers)


@router.delete("/remote-workspaces")
async def delete_remote_workspaces(request: Request) -> dict[str, Any]:
    """Очистка временных папок data/remote_workspaces: только локальный ПК или
    доверенное устройство (гость по PIN — 403)."""
    state = auth_state(request)
    if not (state["isLocal"] or state["isTrusted"]):
        raise HTTPException(403, "TRUSTED_ONLY")
    if not REMOTE_WORKSPACES_DIR.is_dir():
        return {"ok": True, "removed": 0}

    def _cleanup() -> int:
        removed = 0
        for child in REMOTE_WORKSPACES_DIR.iterdir():
            try:
                if child.is_dir():
                    shutil.rmtree(child)
                    removed += 1
                elif child.is_file():
                    child.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    removed = await run_in_threadpool(_cleanup)
    return {"ok": True, "removed": removed}