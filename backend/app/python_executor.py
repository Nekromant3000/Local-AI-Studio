"""Шаг 7.1 — песочница выполнения Python-кода для каждого чата.

Каждый чат получает рабочую папку ``backend/data/sandbox/{chat_id}/``, которая
полностью пересоздаётся перед запуском скрипта: в неё монтируются все локально
доступные вложения чата под своими оригинальными именами (скрипт может открыть
``open("file.csv")`` или ``docx.Document("doc.docx")`` напрямую), затем там же
пишется сам скрипт и результаты его работы.

Выполнение — через интерпретатор бэкенд-venv (``sys.executable``) с жёстким
таймаутом 20 секунд и принудительной кодировкой ``PYTHONIOENCODING=utf-8``.
Графики ``matplotlib`` перехватываются через ``sitecustomize.py`` в рабочей
папке: бэкенд ``Agg``, ``plt.show()`` (и незакрытые фигуры на выходе скрипта)
сохраняются в PNG ``__chart_NNN.png`` и возвращаются base64-списком.

Новые/изменённые файлы рабочей папки отдаются списком ``outputFiles`` со ссылками
``/api/sandbox/{chat_id}/{filename}`` (роут в ``routers/assets.py``).

Шаг 8.1: чат можно привязать к рабочей папке ПК (метаданные в
``data/workspaces/{chat_id}.json``). Тогда скрипт выполняется с ``cwd`` этой
папки — относительные пути указывают на реальные файлы пользователя, а перед
каждым запуском документы папки автоматически снимаются в ``.las_backup/``
(последние 10 снимков, откат — ``restore_workspace_backup``).

Шаг 8.2: корень ``backend`` добавляется в ``PYTHONPATH`` обоих режимов запуска,
поэтому скрипту модели доступна готовая утилита «рентгена» документов:
``from app.docx_inspector import inspect_docx, count_docx_pages``.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .attachments import ATTACHMENT_SLOTS, get_attachment_bytes
from .config import DATA_DIR, WORKSPACE_META_DIR
from .utils import InvalidNameError, atomic_write_json, chat_id_decode, is_within, utc_now_iso

SANDBOX_ROOT = DATA_DIR / "sandbox"

# Шаг 8.2: корень бэкенда в PYTHONPATH скриптов — в коде модели доступна
# готовая утилита ``from app.docx_inspector import inspect_docx, count_docx_pages``
# (структурный «рентген» .docx и точный подсчёт страниц).
BACKEND_ROOT = Path(__file__).resolve().parents[1]

SANDBOX_TIMEOUT_SEC = 20
MAX_STDIO_CHARS = 20_000
MAX_CHART_BYTES = 8 * 1024 * 1024
MAX_CHART_IMAGES = 8
MAX_MOUNT_FILE_BYTES = 60 * 1024 * 1024

SCRIPT_NAME = "__sandbox_script__.py"
SITECUSTOMIZE_NAME = "sitecustomize.py"
STDOUT_NAME = "__stdout__.log"
STDERR_NAME = "__stderr__.log"
CHART_PREFIX = "__chart_"

# Служебные файлы песочницы никогда не попадают в outputFiles.
_INTERNAL_NAMES = {SCRIPT_NAME, SITECUSTOMIZE_NAME, STDOUT_NAME, STDERR_NAME}

INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_RESERVED = re.compile(
    r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE
)
SAFE_CHAT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,180}")

SITECUSTOMIZE_SOURCE = '''"""Автосъём графиков matplotlib в песочнице Local AI Studio (Шаг 7.1)."""
import atexit
import os

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as _plt

    _folder = os.path.dirname(os.path.abspath(__file__))
    _counter = [0]

    def _dump_open_figures():
        for num in _plt.get_fignums():
            _counter[0] += 1
            try:
                figure = _plt.figure(num)
                figure.savefig(
                    os.path.join(_folder, "%s%03d.png" % ("__chart_", _counter[0])),
                    dpi=150,
                )
            except Exception:
                pass
        _plt.close("all")

    _plt.show = _dump_open_figures
    atexit.register(_dump_open_figures)
except Exception:
    pass
'''


def _safe_filename(raw: str, fallback: str) -> str:
    """Оригинальное имя вложения → безопасное имя файла верхнего уровня песочницы."""
    name = Path(str(raw or "")).name
    name = INVALID_FILENAME_CHARS.sub("_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    if WINDOWS_RESERVED.match(name.split(".")[0]):
        name = f"_{name}"
    if len(name) > 140:
        stem = Path(name).stem[:100]
        name = f"{stem}{Path(name).suffix[:12]}"
    return name


def _unique_name(name: str, used: set[str]) -> str:
    if name.lower() not in used:
        used.add(name.lower())
        return name
    stem = Path(name).stem
    suffix = Path(name).suffix
    index = 2
    while True:
        candidate = f"{stem}_{index}{suffix}"
        if candidate.lower() not in used:
            used.add(candidate.lower())
            return candidate
        index += 1


def collect_chat_files(raw: dict[str, Any]) -> list[tuple[str, bytes]]:
    """Собирает все локально доступные вложения чата: ``(имя, байты)``.

    Берутся и ``_localAsset``-описания (уже размонтированные ``sanitize_chat``
    не мешают — читаем исходный JSON через ``get_attachment_bytes``), и inline
    base64 из ``inlineImage/inlineFile``, и Drive-объекты, привязанные к
    локальным файлам папки GAS. Непривязанные Drive/YouTube пропускаются.
    """
    chunks = raw.get("chunkedPrompt", {}).get("chunks", [])
    if not isinstance(chunks, list):
        return []
    files: list[tuple[str, bytes]] = []
    used: set[str] = set()
    for index, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            continue
        for slot in ATTACHMENT_SLOTS:
            if slot == "youtubeVideo":
                continue
            if not isinstance(chunk.get(slot), dict):
                continue
            attachment = get_attachment_bytes(raw, index, slot)
            if attachment is None:
                continue
            raw_bytes, _mime, name = attachment
            if not raw_bytes or len(raw_bytes) > MAX_MOUNT_FILE_BYTES:
                continue
            safe = _unique_name(_safe_filename(name, f"file_{index}"), used)
            files.append((safe, raw_bytes))
    return files


def sandbox_dir_for(chat_id: str) -> Path | None:
    """Папка песочницы чата (или ``None`` для некорректного id)."""
    try:
        chat_id_decode(chat_id)
    except InvalidNameError:
        return None
    if not SAFE_CHAT_ID_RE.fullmatch(chat_id):
        return None
    return SANDBOX_ROOT / chat_id


# ─────────────────────────────────────────────────────────────────────────────
# Шаг 8.1 — рабочая папка ПК: чат можно привязать к произвольной папке диска,
# и Python-скрипты выполняются прямо в ней (cwd = папка, относительные пути
# указывают на реальные файлы пользователя). Перед каждым запуском содержимое
# папки автоматически снимается в ``.las_backup/{метка времени}/`` (только
# .docx/.xlsx/.py/.txt/.md размером до 30 МБ), хранится последние 10 снимков.
# ─────────────────────────────────────────────────────────────────────────────

WORKSPACE_BACKUP_SUBDIR = ".las_backup"
WORKSPACE_BACKUP_EXTENSIONS = {".docx", ".xlsx", ".py", ".txt", ".md"}
MAX_WORKSPACE_BACKUP_FILE_BYTES = 30 * 1024 * 1024
MAX_WORKSPACE_BACKUPS = 10
WORKSPACE_FILE_LIST_LIMIT = 300


class WorkspaceError(ValueError):
    """Ошибка привязки/валидации рабочей папки чата."""


def _workspace_meta_file(chat_id: str) -> Path | None:
    """Файл метаданных привязки ``data/workspaces/{chat_id}.json`` (или None)."""
    try:
        chat_id_decode(chat_id)
    except InvalidNameError:
        return None
    if not SAFE_CHAT_ID_RE.fullmatch(chat_id):
        return None
    return WORKSPACE_META_DIR / f"{chat_id}.json"


def load_workspace_meta(chat_id: str) -> dict[str, Any] | None:
    meta_file = _workspace_meta_file(chat_id)
    if meta_file is None or not meta_file.is_file():
        return None
    try:
        raw = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or not str(raw.get("dir") or "").strip():
        return None
    return raw


def save_workspace_meta(chat_id: str, folder: str | Path) -> dict[str, Any]:
    """Проверяет папку и сохраняет привязку; возвращает обновлённые метаданные."""
    if _workspace_meta_file(chat_id) is None:
        raise WorkspaceError("Некорректный идентификатор чата для рабочей папки.")
    raw_path = str(folder or "").strip().strip('"')
    if not raw_path:
        raise WorkspaceError("Папка не выбрана.")
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError as exc:
        raise WorkspaceError(f"Некорректный путь к папке: {exc}") from exc
    if not resolved.is_dir():
        raise WorkspaceError(f"Папка не существует: {resolved}")
    meta = {"dir": str(resolved), "updatedAt": utc_now_iso()}
    WORKSPACE_META_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(WORKSPACE_META_DIR / f"{chat_id}.json", meta)
    return meta


def clear_workspace_meta(chat_id: str) -> bool:
    meta_file = _workspace_meta_file(chat_id)
    if meta_file is None:
        raise WorkspaceError("Некорректный идентификатор чата для рабочей папки.")
    if not meta_file.is_file():
        return False
    try:
        meta_file.unlink()
    except OSError as exc:
        raise WorkspaceError(f"Не удалось снять привязку: {exc}") from exc
    return True


def workspace_dir_for(chat_id: str) -> Path | None:
    """Привязанная и всё ещё существующая рабочая папка чата (или ``None``)."""
    meta = load_workspace_meta(chat_id)
    if not meta:
        return None
    try:
        resolved = Path(str(meta.get("dir") or "")).expanduser().resolve()
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


def list_workspace_files(workspace: Path) -> list[str]:
    """Имена файлов верхнего уровня рабочей папки (без служебной песочницы)."""
    names: list[str] = []
    try:
        for entry in sorted(workspace.iterdir(), key=lambda p: p.name.lower()):
            if entry.name == WORKSPACE_BACKUP_SUBDIR or entry.name.startswith("."):
                continue
            try:
                if entry.is_file():
                    names.append(entry.name)
            except OSError:
                continue
            if len(names) >= WORKSPACE_FILE_LIST_LIMIT:
                break
    except OSError:
        return []
    return names


def _workspace_scannable_files(workspace: Path):
    """Файлы рабочей папки (рекурсивно), попадающие под правила бэкапа."""
    for path in workspace.rglob("*"):
        try:
            if WORKSPACE_BACKUP_SUBDIR in path.relative_to(workspace).parts:
                continue
            if not path.is_file():
                continue
            if path.suffix.lower() not in WORKSPACE_BACKUP_EXTENSIONS:
                continue
            if path.stat().st_size > MAX_WORKSPACE_BACKUP_FILE_BYTES:
                continue
        except OSError:
            continue
        yield path


def create_workspace_backup(workspace: Path) -> str | None:
    """Снимок_docx/.xlsx/.py/.txt/.md папки в ``.las_backup/{метка}/``.

    Возвращает имя созданного снимка либо ``None`` — если бэкапить нечего.
    Старые снимки сверх ``MAX_WORKSPACE_BACKUPS`` удаляются (самые ранние)."""
    backup_root = workspace / WORKSPACE_BACKUP_SUBDIR
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backup_root / stamp
    suffix = 0
    while target.exists():
        suffix += 1
        target = backup_root / f"{stamp}-{suffix}"
    created = False
    try:
        for path in _workspace_scannable_files(workspace):
            rel = path.relative_to(workspace)
            dest = target / rel
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
                created = True
            except OSError:
                continue
    except OSError:
        return None
    if not created:
        try:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            pass
        return None
    prune_workspace_backups(workspace)
    return target.name


def list_workspace_backups(workspace: Path) -> list[str]:
    backup_root = workspace / WORKSPACE_BACKUP_SUBDIR
    if not backup_root.is_dir():
        return []
    names: list[str] = []
    try:
        for entry in backup_root.iterdir():
            if entry.is_dir():
                names.append(entry.name)
    except OSError:
        return []
    return sorted(names)


def prune_workspace_backups(workspace: Path) -> None:
    names = list_workspace_backups(workspace)
    for name in names[:-MAX_WORKSPACE_BACKUPS]:
        try:
            shutil.rmtree(workspace / WORKSPACE_BACKUP_SUBDIR / name, ignore_errors=True)
        except OSError:
            continue


def restore_workspace_backup(workspace: Path, backup_name: str | None = None) -> tuple[str, int]:
    """Восстанавливает файлы из снимка (по умолчанию — последнего) поверх папки.

    Возвращает ``(имя снимка, количество восстановленных файлов)``;
    ``WorkspaceError`` — если снимков нет."""
    names = list_workspace_backups(workspace)
    if not names:
        raise WorkspaceError("В папке нет ни одного снимка .las_backup для отката.")
    if backup_name:
        if backup_name not in names:
            raise WorkspaceError(f"Снимок не найден: {backup_name}")
    else:
        backup_name = names[-1]
    source = workspace / WORKSPACE_BACKUP_SUBDIR / backup_name
    restored = 0
    for path in source.rglob("*"):
        try:
            if not path.is_file():
                continue
            rel = path.relative_to(source)
            dest = workspace / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            restored += 1
        except OSError:
            continue
    return backup_name, restored


def workspace_info(chat_id: str) -> dict[str, Any] | None:
    """Снимок привязки для UI: путь, существование, счётчики файлов/бэкапов."""
    meta = load_workspace_meta(chat_id)
    if not meta:
        return None
    try:
        resolved = Path(str(meta.get("dir") or "")).expanduser().resolve()
    except OSError:
        resolved = Path(str(meta.get("dir") or ""))
    exists = resolved.is_dir()
    file_names = list_workspace_files(resolved) if exists else []
    backups = list_workspace_backups(resolved) if exists else []
    return {
        "dir": str(resolved),
        "exists": exists,
        "fileCount": len(file_names),
        "fileNames": file_names,
        "backupCount": len(backups),
        "updatedAt": meta.get("updatedAt"),
    }


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """``{относительный путь: (mtime_ns, размер)}`` для diff-а outputFiles."""
    snapshot: dict[str, tuple[int, int]] = {}
    for path in root.rglob("*"):
        try:
            if path.is_file():
                stat = path.stat()
                snapshot[path.relative_to(root).as_posix()] = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            continue
    return snapshot


def _truncate(text: str) -> str:
    text = "" if text is None else (text if isinstance(text, str) else str(text))
    if len(text) <= MAX_STDIO_CHARS:
        return text
    head = text[: MAX_STDIO_CHARS - 400]
    tail = text[-400:]
    return f"{head}\n\n[…вывод обрезан…]\n\n{tail}"


def run_python_code(
    code: str,
    chat_id: str,
    files: list[tuple[str, bytes]] | None = None,
) -> dict[str, Any]:
    """Полный цикл одного запуска: очистка песочницы → монтаж файлов → запуск →
    сбор stdout/stderr, PNG-графиков и списка новых/изменённых файлов.

    Блокирующий — из async-кода звать через ``asyncio.to_thread``.
    """
    started = time.monotonic()
    # Защита от None/не-строки из ReAct-цикла: код и id чата нормализуем заранее.
    if code is None or not str(code).strip():
        return {
            "success": False,
            "stdout": "",
            "stderr": "Пустой код: нечего выполнять.",
            "durationMs": 0,
            "images": [],
            "outputFiles": [],
            "mountedFiles": [],
            "timedOut": False,
            "returnCode": None,
        }
    code = code if isinstance(code, str) else str(code)
    chat_id = "" if chat_id is None else str(chat_id)
    empty_files: dict[str, Any] = {}
    sandbox = sandbox_dir_for(chat_id)
    if sandbox is None:
        return {
            "success": False,
            "stdout": "",
            "stderr": "Некорректный идентификатор чата для песочницы.",
            "durationMs": 0,
            "images": [],
            "outputFiles": [],
            "mountedFiles": [],
            "timedOut": False,
            "returnCode": None,
        }

    # Шаг 8.1: к чату привязана рабочая папка ПК — скрипт выполняется прямо в ней.
    workspace = workspace_dir_for(chat_id)
    if workspace is not None:
        return _run_python_in_workspace(code, chat_id, sandbox, workspace, started)

    # Пересоздаём папку перед каждым запуском: чистая песочница + свежие вложения.
    try:
        if sandbox.exists():
            shutil.rmtree(sandbox, ignore_errors=True)
        sandbox.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "success": False,
            "stdout": "",
            "stderr": f"Не удалось подготовить папку песочницы: {exc}",
            "durationMs": int((time.monotonic() - started) * 1000),
            "images": [],
            "outputFiles": [],
            "mountedFiles": [],
            "timedOut": False,
            "returnCode": None,
        }

    mounted: list[str] = []
    used: set[str] = set()
    for raw_name, payload in files or []:
        name = _unique_name(_safe_filename(raw_name, f"file_{len(mounted) + 1}"), used)
        try:
            (sandbox / name).write_bytes(payload)
            mounted.append(name)
        except OSError:
            continue
    (sandbox / SITECUSTOMIZE_NAME).write_text(SITECUSTOMIZE_SOURCE, encoding="utf-8")
    script_path = sandbox / SCRIPT_NAME
    try:
        script_path.write_text(code, encoding="utf-8")
    except OSError as exc:
        return {
            "success": False,
            "stdout": "",
            "stderr": f"Не удалось записать скрипт: {exc}",
            "durationMs": int((time.monotonic() - started) * 1000),
            "images": [],
            "outputFiles": [],
            "mountedFiles": mounted,
            "timedOut": False,
            "returnCode": None,
        }

    baseline = _snapshot(sandbox)

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["MPLBACKEND"] = "Agg"
    env["PYTHONPATH"] = (
        str(sandbox) + os.pathsep + str(BACKEND_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    )
    env["PYTHONUNBUFFERED"] = "1"

    out_path = sandbox / STDOUT_NAME
    err_path = sandbox / STDERR_NAME
    timed_out = False
    return_code: int | None = None
    try:
        with out_path.open("wb") as out_handle, err_path.open("wb") as err_handle:
            process = subprocess.Popen(
                [sys.executable, "-X", "utf8", SCRIPT_NAME],
                cwd=str(sandbox),
                env=env,
                stdout=out_handle,
                stderr=err_handle,
                stdin=subprocess.DEVNULL,
            )
            try:
                return_code = process.wait(timeout=SANDBOX_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
    except OSError as exc:
        return {
            "success": False,
            "stdout": "",
            "stderr": f"Не удалось запустить интерпретатор: {exc}",
            "durationMs": int((time.monotonic() - started) * 1000),
            "images": [],
            "outputFiles": [],
            "mountedFiles": mounted,
            "timedOut": False,
            "returnCode": None,
        }

    stdout_text = _truncate(out_path.read_text(encoding="utf-8", errors="replace")) \
        if out_path.is_file() else ""
    stderr_text = _truncate(err_path.read_text(encoding="utf-8", errors="replace")) \
        if err_path.is_file() else ""
    if timed_out:
        stderr_text = (
            f"{stderr_text}\n\n[Таймаут {SANDBOX_TIMEOUT_SEC} с: скрипт убит. "
            "Сократите вычисления или добавьте print() по ходу работы.]"
        ).strip()

    # Перехваченные графики (sitecustomize сохраняет __chart_NNN.png).
    images: list[str] = []
    for chart in sorted(sandbox.glob(f"{CHART_PREFIX}*.png"))[:MAX_CHART_IMAGES]:
        try:
            payload = chart.read_bytes()
        except OSError:
            continue
        if 0 < len(payload) <= MAX_CHART_BYTES:
            images.append(base64.b64encode(payload).decode("ascii"))

    # Новые/изменённые файлы рабочей папки — для скачивания через /api/sandbox.
    output_files: list[dict[str, Any]] = []
    for rel_path, (mtime_ns, size) in sorted(_snapshot(sandbox).items()):
        name = Path(rel_path).name
        if name in _INTERNAL_NAMES or name.startswith(CHART_PREFIX) or "__pycache__" in rel_path:
            continue
        if baseline.get(rel_path) == (mtime_ns, size):
            continue
        output_files.append(
            {
                "name": rel_path,
                "size": size,
                "url": f"/api/sandbox/{chat_id}/{rel_path}",
            }
        )

    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "success": (not timed_out) and return_code == 0,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "durationMs": duration_ms,
        "images": images,
        "outputFiles": output_files,
        "mountedFiles": mounted,
        "timedOut": timed_out,
        "returnCode": return_code,
    }


def _run_python_in_workspace(
    code: str,
    chat_id: str,
    run_dir: Path,
    workspace: Path,
    started: float,
) -> dict[str, Any]:
    """Запуск скрипта с ``cwd`` = рабочая папка ПК (Шаг 8.1).

    Служебные файлы (сам скрипт, sitecustomize, логи, графики) лежат во
    временной папке песочницы чата — рабочая папка пользователя ими не
    засоряется и никогда не удаляется. Перед запуском создаётся снимок
    документов/скриптов в ``.las_backup/``; изменённые файлы помечаются в
    ``editedFiles`` (скачивать их не нужно — они уже на диске пользователя).
    """
    try:
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        run_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "success": False,
            "stdout": "",
            "stderr": f"Не удалось подготовить папку запуска: {exc}",
            "durationMs": int((time.monotonic() - started) * 1000),
            "images": [],
            "outputFiles": [],
            "editedFiles": [],
            "mountedFiles": [],
            "workspace": str(workspace),
            "backup": None,
            "timedOut": False,
            "returnCode": None,
        }

    backup_name = create_workspace_backup(workspace)
    baseline = _snapshot(workspace)

    (run_dir / SITECUSTOMIZE_NAME).write_text(SITECUSTOMIZE_SOURCE, encoding="utf-8")
    script_path = run_dir / SCRIPT_NAME
    try:
        script_path.write_text(code, encoding="utf-8")
    except OSError as exc:
        return {
            "success": False,
            "stdout": "",
            "stderr": f"Не удалось записать скрипт: {exc}",
            "durationMs": int((time.monotonic() - started) * 1000),
            "images": [],
            "outputFiles": [],
            "editedFiles": [],
            "mountedFiles": [],
            "workspace": str(workspace),
            "backup": backup_name,
            "timedOut": False,
            "returnCode": None,
        }

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["MPLBACKEND"] = "Agg"
    env["PYTHONPATH"] = (
        str(run_dir) + os.pathsep + str(BACKEND_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    )
    env["PYTHONUNBUFFERED"] = "1"

    out_path = run_dir / STDOUT_NAME
    err_path = run_dir / STDERR_NAME
    timed_out = False
    return_code: int | None = None
    try:
        with out_path.open("wb") as out_handle, err_path.open("wb") as err_handle:
            process = subprocess.Popen(
                [sys.executable, "-X", "utf8", str(script_path)],
                cwd=str(workspace),
                env=env,
                stdout=out_handle,
                stderr=err_handle,
                stdin=subprocess.DEVNULL,
            )
            try:
                return_code = process.wait(timeout=SANDBOX_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
    except OSError as exc:
        return {
            "success": False,
            "stdout": "",
            "stderr": f"Не удалось запустить интерпретатор: {exc}",
            "durationMs": int((time.monotonic() - started) * 1000),
            "images": [],
            "outputFiles": [],
            "editedFiles": [],
            "mountedFiles": [],
            "workspace": str(workspace),
            "backup": backup_name,
            "timedOut": False,
            "returnCode": None,
        }

    stdout_text = _truncate(out_path.read_text(encoding="utf-8", errors="replace")) \
        if out_path.is_file() else ""
    stderr_text = _truncate(err_path.read_text(encoding="utf-8", errors="replace")) \
        if err_path.is_file() else ""
    if timed_out:
        stderr_text = (
            f"{stderr_text}\n\n[Таймаут {SANDBOX_TIMEOUT_SEC} с: скрипт убит. "
            "Сократите вычисления или добавьте print() по ходу работы.]"
        ).strip()

    images: list[str] = []
    for chart in sorted(run_dir.glob(f"{CHART_PREFIX}*.png"))[:MAX_CHART_IMAGES]:
        try:
            payload = chart.read_bytes()
        except OSError:
            continue
        if 0 < len(payload) <= MAX_CHART_BYTES:
            images.append(base64.b64encode(payload).decode("ascii"))

    # Файлы рабочей папки, созданные/изменённые скриптом (скачивание не нужно).
    edited_files: list[str] = []
    for rel_path, (mtime_ns, size) in sorted(_snapshot(workspace).items()):
        if WORKSPACE_BACKUP_SUBDIR in Path(rel_path).parts:
            continue
        if baseline.get(rel_path) == (mtime_ns, size):
            continue
        edited_files.append(rel_path)

    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "success": (not timed_out) and return_code == 0,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "durationMs": duration_ms,
        "images": images,
        "outputFiles": [],
        "editedFiles": edited_files,
        "mountedFiles": [],
        "workspace": str(workspace),
        "backup": backup_name,
        "timedOut": timed_out,
        "returnCode": return_code,
    }


def is_safe_sandbox_path(path: Path, sandbox: Path) -> bool:
    """Путь лежит строго внутри папки песочницы (защита от path traversal)."""
    return is_within(path, sandbox)
