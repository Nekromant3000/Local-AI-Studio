"""Асинхронный раннер CLI-агента (Харнес): opencode / claude / gemini / custom.

Проход 1 — только настройки и сам модуль запуска; эндпоинт запуска и
интеграция с генерацией (llm.py / Composer.tsx) добавляются позже.

Модель запуска:
* ``stream_harness(prompt, workspace_dir, ...)`` — асинхронный генератор строк
  вывода (stdout+stderr) в реальном времени; принимает ``cancel_event``
  (``asyncio.Event``) для мягкой отмены.
* Проверки безопасности:
  - запуск разрешён только локальному ПК или доверенному устройству
    (``is_local or is_trusted``);
  - ``workspace_dir`` обязана быть непустой и существующей;
  - запрещена рабочая папка, совпадающая (или вложенная) с оригинальными
    чатами Google AI Studio (``%USERPROFILE%\\Documents\\Google AI Studio``
    или выбранный ``chatDir``) — оригиналы чатов не трогаем никогда.
* Многострочный промпт НИКОГДА не передаётся аргументом командной строки
  (кавычки и переносы ломают парсер PowerShell/cmd): текст пишется во
  временный UTF-8 файл в ``tempfile.gettempdir()``, а команда читает его
  через ``$prompt = Get-Content -Raw -Encoding UTF8 '...'; opencode run $prompt``;
  файл удаляется в ``finally``.
* ``harnessShowTerminal == true`` (Windows): процесс стартует в отдельном
  видимом окне PowerShell; сразу при открытии печатается заголовок запуска
  (``Write-Host``: агент, рабочая папка, статус), чтобы окно не выглядело
  пустым чёрным экраном; вывод дублируется через ``Out-File -Encoding utf8
  -Append`` во временный лог-файл (совместимо с PowerShell 5.1, где у
  ``Tee-Object`` НЕТ параметра ``-Encoding``), а раннер параллельно читает
  новые строки из лога;
  при ненулевом коде возврата окно удерживается открытым (``Read-Host``),
  чтобы ошибка была видна пользователю.
* ``harnessShowTerminal == false``: запуск через ``asyncio``-процесс PowerShell
  с построчным захватом ``stdout``/``stderr`` и поддержкой отмены.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator

from .config import (
    CHAT_DIR,
    DEFAULT_CHAT_DIR,
    DEFAULT_HARNESS_CUSTOM_CMD,
    DEFAULT_HARNESS_PRESET,
    HARNESS_PRESET_COMMANDS,
    HARNESS_PRESETS,
    load_settings,
)

IS_WINDOWS = os.name == "nt"

# Интервал опроса лог-файла в режиме видимого терминала (секунды).
LOG_POLL_INTERVAL = 0.25
# Интервал проверки cancel_event в скрытом режиме (секунды).
CANCEL_POLL_INTERVAL = 0.25

# Кодовая страница 65001 (UTF-8) + UTF-8 для ввода/вывода консоли: без этого
# PowerShell на Windows пишет в лог-файл и перенаправление в OEM/UTF-16LE,
# кириллица превращается в кракозябры. NO_COLOR отключает ANSI-раскраски CLI.
PS_UTF8_PREAMBLE = (
    "chcp 65001 > $null; "
    "$OutputEncoding = [Console]::InputEncoding = [Console]::OutputEncoding = "
    "[System.Text.UTF8Encoding]::new(); "
    "$env:PYTHONIOENCODING = 'utf-8'; "
    "$env:NO_COLOR = '1'"
)

# Сырые ANSI escape-последовательности (цвета и пр.), которые остаются в выводе.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def _strip_ansi(text: str) -> str:
    """Удаляет сырые ANSI escape-коды из строки вывода."""
    return _ANSI_RE.sub("", text)


def _decode_log_chunk(chunk: bytes) -> str:
    """Декодирует байты лог-файла: сначала UTF-8 (с BOM — utf-8-sig), при
    ошибке fallback на UTF-16-LE (старое поведение PowerShell Tee-Object)."""
    try:
        return chunk.decode("utf-8-sig")
    except UnicodeDecodeError:
        return chunk.decode("utf-16-le", errors="replace")


class HarnessError(RuntimeError):
    """Отказ в запуске CLI-агента или ошибка выполнения."""


# ─── Разрешение команды и проверка безопасности ─────────────────────────────


def resolve_harness_command(settings: dict[str, Any], prompt_token: str) -> str:
    """Собирает командную строку из пресета/кастомной команды, подставляя
    ``{prompt}`` в шаблон.

    ``prompt_token`` — НЕ сам текст промпта, а токен-ссылка на него (например
    переменная PowerShell ``$prompt``, содержимое которой читается из
    временного UTF-8 файла). Прямая подстановка многострочного текста с
    кавычками ломает парсер PowerShell/cmd, поэтому промпт передаётся файлом.
    """
    preset = str(settings.get("harnessPreset") or DEFAULT_HARNESS_PRESET)
    preset = preset.strip().lower()
    if preset == "custom":
        template = str(settings.get("harnessCustomCmd") or DEFAULT_HARNESS_CUSTOM_CMD)
    elif preset in HARNESS_PRESET_COMMANDS:
        template = HARNESS_PRESET_COMMANDS[preset]
    else:
        raise HarnessError(
            f"Неизвестный пресет CLI-агента: {preset!r} "
            f"(доступно: {', '.join(HARNESS_PRESETS)})"
        )
    if not template.strip():
        raise HarnessError("Шаблон команды CLI-агента пуст.")
    return template.replace("{prompt}", prompt_token)


def write_prompt_file(prompt_text: str) -> Path:
    """Записывает текст промпта во временный UTF-8 файл в ``tempfile.gettempdir()``.

    Возвращает путь к файлу; вызывающий обязан удалить его в ``finally``.
    """
    fd, path = tempfile.mkstemp(
        prefix="las-harness-prompt-", suffix=".txt", dir=tempfile.gettempdir()
    )
    prompt_file = Path(path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(prompt_text)
    except OSError:
        with contextlib.suppress(OSError):
            prompt_file.unlink(missing_ok=True)
        raise
    return prompt_file


def _ps_quote(path: Path) -> str:
    """Экранирует путь для одинарных кавычек PowerShell ('' — апостроф)."""
    return str(path).replace("'", "''")


def _powershell_argv(command: str, prompt_file: Path) -> list[str]:
    """Полный argv запуска команды в PowerShell: промпт читается из временного
    UTF-8 файла в переменную ``$prompt``, а не передаётся аргументом."""
    ps_command = (
        f"{PS_UTF8_PREAMBLE}; "
        f"$prompt = Get-Content -Raw -Encoding UTF8 '{_ps_quote(prompt_file)}'; {command}"
    )
    return [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        ps_command,
    ]


def _sh_argv(command: str, prompt_file: Path) -> list[str]:
    """POSIX-фолбэк: промпт читается из файла в переменную оболочки."""
    script = f'_prompt="$(cat {shlex.quote(str(prompt_file))})"; {command}'
    return ["/bin/sh", "-c", script]


def _run_argv(command: str, prompt_file: Path) -> list[str]:
    """argv запуска команды с промптом из временного файла (Windows — PowerShell)."""
    if IS_WINDOWS:
        return _powershell_argv(command, prompt_file)
    return _sh_argv(command, prompt_file)


def _protected_roots() -> list[Path]:
    """Корни защищённых папок: оригинальные чаты Google AI Studio (текущий
    chatDir и дефолтная папка Documents). Туда запуск харнеса запрещён."""
    roots: list[Path] = []
    for candidate in (CHAT_DIR, DEFAULT_CHAT_DIR):
        try:
            resolved = Path(candidate).expanduser().resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def is_protected_workspace(path: Path) -> bool:
    """True, если ``path`` совпадает с защищённой папкой оригинальных чатов
    Google AI Studio или лежит внутри неё."""
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        return True  # не удалось разрешить путь — считаем защищённым
    for root in _protected_roots():
        if resolved == root or root in resolved.parents:
            return True
    return False


def validate_workspace(workspace_dir: str | Path) -> Path:
    """Проверяет рабочую папку: непустая, существует, не защищённая."""
    raw = str(workspace_dir or "").strip().strip('"')
    if not raw:
        raise HarnessError("Рабочая папка не выбрана (workspaceDir пуста).")
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError as exc:
        raise HarnessError(f"Некорректный путь к рабочей папке: {exc}") from exc
    if not resolved.is_dir():
        raise HarnessError(f"Рабочая папка не существует: {resolved}")
    if is_protected_workspace(resolved):
        raise HarnessError(
            "Запуск запрещён: рабочая папка совпадает с оригинальными чатами "
            "Google AI Studio. Выберите отдельную рабочую папку."
        )
    return resolved


# ─── Скрытый режим: asyncio shell-процесс с построчным захватом ─────────────


async def _stream_hidden(
    command: str,
    prompt_file: Path,
    workspace: Path,
    cancel_event: asyncio.Event | None,
) -> AsyncIterator[str]:
    """Запуск без видимого окна: stdout+stderr построчно, отмена через
    cancel_event (процесс убивается, readline разблокируется).

    Команда выполняется через PowerShell (Windows), где многострочный промпт
    читается из временного UTF-8 файла в переменную ``$prompt`` — прямой
    аргумент командной строки с кавычками и переносами ломает парсер."""
    proc = await asyncio.create_subprocess_exec(
        *_run_argv(command, prompt_file),
        cwd=str(workspace),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
    )

    async def _watch_cancel() -> None:
        assert cancel_event is not None
        while not cancel_event.is_set():
            await asyncio.sleep(CANCEL_POLL_INTERVAL)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    watcher: asyncio.Task[None] | None = None
    if cancel_event is not None:
        watcher = asyncio.create_task(_watch_cancel())
    try:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            yield _strip_ansi(line.decode("utf-8", errors="replace").rstrip("\r\n"))
        await proc.wait()
    finally:
        if watcher is not None:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher


# ─── Видимый терминал (Windows): PowerShell + Out-File в лог-файл ───────────


def _read_new_lines(log_file: Path, offset: int) -> tuple[list[str], int]:
    """Читает из лог-файла ПОЛНЫЕ строки, появившиеся после ``offset`` (байт).

    Незавершённая хвостовая строка (без ``\\n``) остаётся в буфере файла:
    offset сдвигается только до последнего полного перевода строки, поэтому
    строка отдаётся ровно один раз и только когда дописана целиком."""
    lines: list[str] = []
    try:
        with log_file.open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return lines, offset
    if not chunk:
        return lines, offset
    cut = chunk.rfind(b"\n")
    if cut < 0:
        # Ни одной завершённой строки пока нет — ждём продолжения.
        return lines, offset
    complete = chunk[: cut + 1]
    text = _decode_log_chunk(complete)
    lines.extend(
        _strip_ansi(part).rstrip("\r") for part in text.split("\n")[:-1]
    )
    return lines, offset + cut + 1


async def _stream_with_terminal(
    command: str,
    prompt_file: Path,
    workspace: Path,
    cancel_event: asyncio.Event | None,
    agent_name: str = "CLI-агент",
) -> AsyncIterator[str]:
    """Видимое окно PowerShell на ПК: команда выполняется в нём, вывод
    печатается в окно и дублируется через ``Out-File -Encoding utf8 -Append``
    во временный лог (PowerShell 5.1 не поддерживает ``Tee-Object -Encoding``,
    поэтому используется конвейер ``ForEach-Object { $_; $_ | Out-File ... }``),
    раннер читает лог построчно в реальном времени.

    Сразу при открытии окна печатается заголовок запуска (``Write-Host``:
    имя агента, рабочая папка, статус) — окно никогда не выглядит пустым
    чёрным экраном, пока дочерняя CLI-утилита ещё буферизует вывод.

    Многострочный промпт передаётся НЕ аргументом командной строки (иначе
    PowerShell/cmd ломается на кавычках и переносах), а читается из
    временного UTF-8 файла: ``$prompt = Get-Content -Raw -Encoding UTF8 ...``.
    При ненулевом коде возврата окно остаётся открытым (Read-Host), чтобы
    пользователь успел увидеть ошибку."""
    fd, log_path = tempfile.mkstemp(prefix="las-harness-", suffix=".log")
    os.close(fd)
    log_file = Path(log_path)
    safe_log = _ps_quote(log_file)
    safe_agent = str(agent_name or "CLI-агент").replace("'", "''")
    # Заголовок пишется в консоль хоста (не в stdout-конвейер), поэтому в лог
    # не попадает и раннер его не дублирует — он только для видимого окна.
    header = (
        f"Write-Host '=== {safe_agent} — Local-AI-Studio ===' -ForegroundColor Cyan; "
        "Write-Host ('Рабочая папка: ' + $PWD.Path); "
        "Write-Host 'Выполняется задача... вывод появится ниже.'; "
    )
    ps_command = (
        f"{PS_UTF8_PREAMBLE}; "
        "$ErrorActionPreference = 'Continue'; "
        f"{header}"
        f"$prompt = Get-Content -Raw -Encoding UTF8 '{_ps_quote(prompt_file)}'; "
        f"& {{ {command} 2>&1 }} | ForEach-Object {{ $_; $_ | Out-File -FilePath '{safe_log}' -Encoding utf8 -Append }}; "
        'if ($LASTEXITCODE -ne 0) { Read-Host "Ошибка CLI-агента. Нажмите Enter" }'
    )
    creationflags = (
        getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010) if IS_WINDOWS else 0
    )
    proc = await asyncio.create_subprocess_exec(
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        ps_command,
        cwd=str(workspace),
        creationflags=creationflags,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
    offset = 0
    try:
        while True:
            new_lines, offset = _read_new_lines(log_file, offset)
            for line in new_lines:
                yield line
            if proc.returncode is not None:
                # Процесс завершился: дочитываем остаток лога и выходим.
                new_lines, offset = _read_new_lines(log_file, offset)
                for line in new_lines:
                    yield line
                break
            if cancel_event is not None and cancel_event.is_set():
                break
            await asyncio.sleep(LOG_POLL_INTERVAL)
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        with contextlib.suppress(OSError):
            log_file.unlink(missing_ok=True)


# ─── Публичный API ──────────────────────────────────────────────────────────


async def stream_harness(
    prompt: str,
    workspace_dir: str | Path,
    *,
    is_local: bool = False,
    is_trusted: bool = False,
    cancel_event: asyncio.Event | None = None,
    settings: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    """Потоковый запуск CLI-агента в ``workspace_dir``: даёт строки вывода
    (stdout+stderr) по мере появления.

    Бросает ``HarnessError`` при отказе в запуске (гость, пустая/защищённая
    папка, неизвестный пресет, пустой промпт).
    """
    if not (is_local or is_trusted):
        raise HarnessError(
            "Запуск CLI-агента доступен только локальному ПК или доверенному устройству."
        )
    prompt_text = str(prompt or "").strip()
    if not prompt_text:
        raise HarnessError("Пустой промпт CLI-агента.")
    current = settings if settings is not None else load_settings()
    workspace = validate_workspace(workspace_dir)
    show_terminal = bool(current.get("harnessShowTerminal", False))
    # Промпт передаётся через временный UTF-8 файл: прямая подстановка
    # многострочного текста с кавычками в аргумент команды ломает парсер
    # PowerShell/cmd (окно закрывается с ошибкой почти мгновенно).
    prompt_file = write_prompt_file(prompt_text)
    try:
        command = resolve_harness_command(current, "$prompt")
        if show_terminal and IS_WINDOWS:
            async for line in _stream_with_terminal(
                command,
                prompt_file,
                workspace,
                cancel_event,
                agent_name=str(current.get("harnessPreset") or "").strip() or "CLI-агент",
            ):
                yield line
        else:
            async for line in _stream_hidden(
                command, prompt_file, workspace, cancel_event
            ):
                yield line
    finally:
        with contextlib.suppress(OSError):
            prompt_file.unlink(missing_ok=True)


async def run_harness(
    prompt: str,
    workspace_dir: str | Path,
    *,
    is_local: bool = False,
    is_trusted: bool = False,
    cancel_event: asyncio.Event | None = None,
    settings: dict[str, Any] | None = None,
) -> list[str]:
    """Совместимость «дождаться конца»: собирает весь вывод в список строк."""
    lines: list[str] = []
    async for line in stream_harness(
        prompt,
        workspace_dir,
        is_local=is_local,
        is_trusted=is_trusted,
        cancel_event=cancel_event,
        settings=settings,
    ):
        lines.append(line)
    return lines
