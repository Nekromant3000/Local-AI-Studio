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
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .attachments import ATTACHMENT_SLOTS, get_attachment_bytes
from .config import DATA_DIR
from .utils import InvalidNameError, chat_id_decode, is_within

SANDBOX_ROOT = DATA_DIR / "sandbox"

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
    env["PYTHONPATH"] = str(sandbox) + os.pathsep + env.get("PYTHONPATH", "")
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


def is_safe_sandbox_path(path: Path, sandbox: Path) -> bool:
    """Путь лежит строго внутри папки песочницы (защита от path traversal)."""
    return is_within(path, sandbox)
