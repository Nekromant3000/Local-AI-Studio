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
* ``harnessShowTerminal == true`` (Windows): сам процесс CLI-агента запускается
  В ФОНЕ (скрыто) со стандартным выводом в UTF-8 лог-файл, а параллельно
  открывается видимое окно консоли через классический хост ``conhost.exe``
  (НЕ Windows Terminal: перехват CREATE_NEW_CONSOLE из фонового сервера даёт
  чёрное окно без привязки stdout), которое живьём стримит этот лог командой
  ``Get-Content -Path '<log>' -Wait -Encoding UTF8`` (внутри ``Start-Job``,
  чтобы окно могло закрыться после завершения агента). В начале окна печатается
  заголовок (``Write-Host``: агент, рабочая папка, статус) — чёрного экрана нет;
  после завершения процесса окно закрывается автоматически (успех) или
  удерживается открытым (``Read-Host`` при ошибке). Раннер параллельно читает
  те же новые строки из лога и отдаёт их в SSE-поток.
* ``harnessShowTerminal == false``: запуск через ``asyncio``-процесс PowerShell
  с построчным захватом ``stdout``/``stderr`` и поддержкой отмены.
* Watchdog (обе режима): если агент не выдаёт ни одной новой строки дольше
  ``HARNESS_STALL_TIMEOUT_SEC`` (150 с) или превышен общий лимит
  ``HARNESS_TOTAL_TIMEOUT_SEC`` (420 с), процесс принудительно завершается,
  а в поток отдаётся сообщение об обрыве по таймауту.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import subprocess
import tempfile
import time
from collections.abc import Callable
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
# Интервал проверки watchdog-таймера в stream_harness (секунды).
WATCHDOG_POLL_INTERVAL = 1.0

# Watchdog-защита от зависания CLI-агента: если агент не выдаёт ни одной новой
# строки вывода дольше HARNESS_STALL_TIMEOUT_SEC секунд (или превышен общий
# лимит HARNESS_TOTAL_TIMEOUT_SEC), процесс принудительно завершается и в
# поток отдаётся сообщение об обрыве по таймауту.
HARNESS_STALL_TIMEOUT_SEC = 150.0
HARNESS_TOTAL_TIMEOUT_SEC = 420.0

# Сообщение об обрыве по таймауту (уходит и в SSE-поток, и в output харнеса).
HARNESS_TIMEOUT_MESSAGE = (
    "⏱ Обрыв по таймауту: CLI-агент не выдавал вывода дольше "
    f"{int(HARNESS_STALL_TIMEOUT_SEC)} секунд (или превышен общий лимит "
    f"{int(HARNESS_TOTAL_TIMEOUT_SEC)} секунд) — процесс принудительно завершён."
)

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


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    """Принудительно завершает процесс CLI-агента (watchdog / отмена).

    На Windows убивается ВЕСЬ ДЕРЕВО процессов (``taskkill /F /T``): команда
    выполняется через PowerShell-обёртку, и без /T дочерний opencode/claude
    переживёт смерть обёртки и продолжит висеть, удерживая лог-файл."""
    if proc.returncode is not None:
        return
    if IS_WINDOWS and proc.pid:
        with contextlib.suppress(Exception):
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            with contextlib.suppress(Exception):
                await asyncio.wait_for(killer.wait(), timeout=10)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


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
    process_callback: Callable[[int], None] | None = None,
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
    # Мгновенная отмена по кнопке «Остановить»: PID дерева процессов отдаётся
    # наружу (роутер /cancel убивает его taskkill /F /T /PID немедленно, не
    # дожидаясь опроса cancel_event и закрытия SSE-соединения Uvicorn).
    if process_callback is not None and proc.pid:
        process_callback(proc.pid)

    async def _watch_cancel() -> None:
        assert cancel_event is not None
        while not cancel_event.is_set():
            await asyncio.sleep(CANCEL_POLL_INTERVAL)
        # Отмена («Остановить»): убиваем ВЕСЬ ДЕРЕВО процессов (taskkill /F /T
        # на Windows перед proc.kill()), иначе дочерний opencode.exe переживёт
        # смерть PowerShell-обёртки и продолжит жечь токены в LM Studio.
        await _terminate_process(proc)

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
        # Отмена (watchdog-таймер stream_harness или закрытие потребителя):
        # процесс агента убивается вместе с деревом, иначе PowerShell-обёртка
        # и её дочерний CLI останутся висеть.
        await _terminate_process(proc)


# ─── Видимый терминал (Windows): фоновый агент + живое окно Get-Content -Wait ─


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


def _build_tail_command(log_file: Path, exit_file: Path, workspace: Path, agent_name: str) -> str:
    """Командная строка видимого окна «живого лога» (PowerShell 5.1).

    Окно НЕ запускает агента само (иначе opencode/конвейер перехватывает буфер
    экрана и окно выглядит чёрным): оно только стримит UTF-8 лог-файл команды
    ``Get-Content -Path '<log>' -Wait -Encoding UTF8``, запущенной внутри
    ``Start-Job``. В цикле опроса окно печатает новые строки (``Receive-Job``)
    и ждёт файл-сентинель ``<log>.exit``, который раннер пишет после завершения
    процесса агента. После сентинеля: долив хвоста лога, остановка job и
    автозакрытие (успех, код 0) либо пауза ``Read-Host`` (ошибка). В конце
    окно само удаляет лог и сентинель."""
    safe_log = _ps_quote(log_file)
    safe_exit = _ps_quote(exit_file)
    safe_workspace = _ps_quote(workspace)
    safe_agent = str(agent_name or "CLI-агент").replace("'", "''")
    return (
        f"{PS_UTF8_PREAMBLE}; "
        f"Write-Host '=== {safe_agent} — Local-AI-Studio ===' -ForegroundColor Cyan; "
        f"Write-Host ('Рабочая папка: {safe_workspace}'); "
        "Write-Host 'Живой лог CLI-агента — строки появляются в реальном времени.'; "
        f"$job = Start-Job -ScriptBlock {{ param($p) Get-Content -Path $p -Wait -Encoding UTF8 }} "
        f"-ArgumentList '{safe_log}'; "
        f"while (-not (Test-Path -LiteralPath '{safe_exit}')) {{ "
        "Receive-Job -Job $job -ErrorAction SilentlyContinue | ForEach-Object { Write-Host ([string]$_) }; "
        "Start-Sleep -Milliseconds 300 "
        # ВАЖНО: это НЕ f-string, поэтому закрывающая скобка while — одна '}'.
        # (Раньше здесь было '}}' — литеральные две скобки давали ParserError
        # PowerShell "UnexpectedToken '}'", окно закрывалось мгновенно.)
        "}; "
        "Start-Sleep -Milliseconds 800; "
        "Receive-Job -Job $job -ErrorAction SilentlyContinue | ForEach-Object { Write-Host ([string]$_) }; "
        "Stop-Job -Job $job -ErrorAction SilentlyContinue; "
        "Remove-Job -Job $job -Force -ErrorAction SilentlyContinue; "
        f"$code = (Get-Content -Raw -LiteralPath '{safe_exit}' -ErrorAction SilentlyContinue); "
        "if ($code -and $code.Trim() -ne '0') { "
        "Write-Host ('CLI-агент завершился с ошибкой (код ' + $code.Trim() + ').') -ForegroundColor Red; "
        "Read-Host 'Нажмите Enter, чтобы закрыть окно' "
        "} else { "
        "Write-Host 'Готово. Окно закроется автоматически через 3 секунды.' -ForegroundColor Green; "
        "Start-Sleep -Seconds 3 "
        "}; "
        f"Remove-Item -LiteralPath '{safe_log}','{safe_exit}' -ErrorAction SilentlyContinue"
    )


async def _stream_with_terminal(
    command: str,
    prompt_file: Path,
    workspace: Path,
    cancel_event: asyncio.Event | None,
    agent_name: str = "CLI-агент",
    process_callback: Callable[[int], None] | None = None,
) -> AsyncIterator[str]:
    """Настоящее живое окно логов на ПК (Windows).

    Процесс CLI-агента запускается В ФОНЕ (скрыто), а его stdout+stderr пишутся
    напрямую в UTF-8 лог-файл — никакого чёрного экрана с перехваченным буфером.
    Параллельно открывается видимое окно консоли, которое стримит этот лог
    ``Get-Content -Wait`` (см. ``_build_tail_command``): заголовок через
    ``Write-Host``, строки в реальном времени, автозакрытие после успеха или
    пауза ``Read-Host`` при ошибке.

    Раннер параллельно читает те же новые строки из лога и отдаёт их в
    SSE-поток. После завершения процесса пишется файл-сентинель с кодом возврата,
    дочитывается остаток лога, временные файлы удаляются."""
    fd, log_path = tempfile.mkstemp(prefix="las-harness-", suffix=".log")
    os.close(fd)
    log_file = Path(log_path)
    exit_file = log_file.with_name(log_file.name + ".exit")
    # Лог-файл гарантированно существует ДО запуска окна Get-Content -Wait:
    # иначе окно мгновенно закрывается с ошибкой «файл не найден».
    log_file.touch(exist_ok=True)

    tail_launched = False
    with log_file.open("ab", buffering=0) as log_handle:
        # 1) Агент — в фоне, вывод прямо в UTF-8 лог-файл (stderr слитно).
        proc = await asyncio.create_subprocess_exec(
            *_run_argv(command, prompt_file),
            cwd=str(workspace),
            stdout=log_handle,
            stderr=asyncio.subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        # Мгновенная отмена по кнопке «Остановить»: PID дерева процессов отдаётся
        # наружу (роутер /cancel убивает его taskkill /F /T /PID немедленно).
        if process_callback is not None and proc.pid:
            process_callback(proc.pid)
        waiter = asyncio.create_task(proc.wait())

        # 2) Видимое окно живого лога (Get-Content -Wait по тому же файлу).
        #    ВАЖНО (Windows 11): запуск через классический хост консоли
        #    ``conhost.exe powershell …`` БЕЗ CREATE_NEW_CONSOLE и БЕЗ
        #    stdin=DEVNULL. Прямой вызов powershell.exe с CREATE_NEW_CONSOLE
        #    из фонового сервера перехватывается Windows Terminal без привязки
        #    stdout — окно открывается абсолютно чёрным. conhost.exe открывает
        #    нативное окно консоли, где Write-Host и Get-Content -Wait рисуют
        #    текст напрямую в буфер экрана.
        tail_proc: asyncio.subprocess.Process | None = None
        if IS_WINDOWS:
            try:
                tail_proc = await asyncio.create_subprocess_exec(
                    "conhost",
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    _build_tail_command(log_file, exit_file, workspace, agent_name),
                    cwd=str(workspace),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                tail_launched = True
            except OSError:
                # Окно не открылось — лог всё равно уходит в SSE-поток.
                tail_proc = None

        offset = 0
        try:
            while True:
                new_lines, offset = _read_new_lines(log_file, offset)
                for line in new_lines:
                    yield line
                if waiter.done():
                    # Процесс завершился: дочитываем остаток лога и выходим.
                    new_lines, offset = _read_new_lines(log_file, offset)
                    for line in new_lines:
                        yield line
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break
                await asyncio.sleep(LOG_POLL_INTERVAL)
        finally:
            # Отмена (cancel_event / watchdog) или закрытие потребителя: убиваем
            # ВЕСЬ ДЕРЕВО процессов CLI-агента (taskkill /F /T на Windows перед
            # proc.kill()), иначе дочерний opencode.exe продолжит генерацию и
            # тратить токены в LM Studio после нажатия «Остановить».
            await _terminate_process(proc)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await waiter
            # Сентинель с кодом возврата: видимое окно по нему закрывается/жмёт паузу.
            exit_code = proc.returncode if proc.returncode is not None else -1
            with contextlib.suppress(OSError):
                exit_file.write_text(str(exit_code), encoding="utf-8")
            # Очистка: если окно живого лога открыто, оно удалит файлы само
            # (лог может быть ещё занят его Get-Content -Wait — тогда пропуск).
            with contextlib.suppress(OSError):
                log_file.unlink(missing_ok=True)
            if not tail_launched:
                with contextlib.suppress(OSError):
                    exit_file.unlink(missing_ok=True)


# ─── Публичный API ──────────────────────────────────────────────────────────


async def stream_harness(
    prompt: str,
    workspace_dir: str | Path,
    *,
    is_local: bool = False,
    is_trusted: bool = False,
    cancel_event: asyncio.Event | None = None,
    settings: dict[str, Any] | None = None,
    process_callback: Callable[[int], None] | None = None,
) -> AsyncIterator[str]:
    """Потоковый запуск CLI-агента в ``workspace_dir``: даёт строки вывода
    (stdout+stderr) по мере появления.

    Бросает ``HarnessError`` при отказе в запуске (гость, пустая/защищённая
    папка, неизвестный пресет, пустой промпт).

    Watchdog-защита от зависания: внутренний генератор стриминга крутится
    фоновой задачей-накачкой в ``asyncio.Queue``, а здесь строки расходуются
    через ``wait_for`` с периодом ``WATCHDOG_POLL_INTERVAL``. Если агент не
    выдаёт ни одной новой строки дольше ``HARNESS_STALL_TIMEOUT_SEC`` секунд
    (или превышен общий лимит ``HARNESS_TOTAL_TIMEOUT_SEC``), задача
    накачки отменяется — это убивает процесс CLI-агента в ``finally``
    внутреннего генератора — и в поток отдаётся сообщение об обрыве по
    таймауту."""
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

    queue: asyncio.Queue[Any] = asyncio.Queue()
    done_marker = object()
    pump_error: BaseException | None = None

    async def _pump() -> None:
        """Фоновая накачка строк внутреннего генератора в очередь."""
        nonlocal pump_error
        try:
            if show_terminal and IS_WINDOWS:
                inner = _stream_with_terminal(
                    command,
                    prompt_file,
                    workspace,
                    cancel_event,
                    agent_name=str(current.get("harnessPreset") or "").strip() or "CLI-агент",
                    process_callback=process_callback,
                )
            else:
                inner = _stream_hidden(
                    command, prompt_file, workspace, cancel_event, process_callback
                )
            async for line in inner:
                await queue.put(line)
        except BaseException as exc:  # noqa: BLE001 — пробросим потребителю ниже
            pump_error = exc
        finally:
            queue.put_nowait(done_marker)

    try:
        command = resolve_harness_command(current, "$prompt")
    except HarnessError:
        with contextlib.suppress(OSError):
            prompt_file.unlink(missing_ok=True)
        raise

    pump_task = asyncio.create_task(_pump())
    started_at = time.monotonic()
    last_line_at = started_at
    timed_out = False
    try:
        while True:
            try:
                item = await asyncio.wait_for(
                    queue.get(), timeout=WATCHDOG_POLL_INTERVAL
                )
            except asyncio.TimeoutError:
                now = time.monotonic()
                if (
                    now - last_line_at >= HARNESS_STALL_TIMEOUT_SEC
                    or now - started_at >= HARNESS_TOTAL_TIMEOUT_SEC
                ):
                    timed_out = True
                    break
                continue
            if item is done_marker:
                break
            last_line_at = time.monotonic()
            yield item
    finally:
        # Отмена задачи накачки проталкивает CancelledError во внутренний
        # генератор — его finally убивает процесс CLI-агента.
        if not pump_task.done():
            pump_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pump_task
        with contextlib.suppress(OSError):
            prompt_file.unlink(missing_ok=True)

    if timed_out:
        yield HARNESS_TIMEOUT_MESSAGE
    elif pump_error is not None:
        raise pump_error


async def run_harness(
    prompt: str,
    workspace_dir: str | Path,
    *,
    is_local: bool = False,
    is_trusted: bool = False,
    cancel_event: asyncio.Event | None = None,
    settings: dict[str, Any] | None = None,
    process_callback: Callable[[int], None] | None = None,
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
        process_callback=process_callback,
    ):
        lines.append(line)
    return lines
