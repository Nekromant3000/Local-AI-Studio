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
  (НЕ Windows Terminal). ВАЖНО (проверено эмпирически на Windows 11):
  прямой ``CreateProcess`` для ``conhost.exe`` из фонового сервера без
  видимой консоли убивается мгновенно (окно не появляется вообще), а запуск
  ``powershell.exe`` с ``CREATE_NEW_CONSOLE`` даёт невидимую консоль;
  гарантированно работает ТОЛЬКО ``Start-Process conhost.exe …`` внутри
  powershell-обёртки. Логика окна живьём стримит лог агентом — отдельным
  скриптом ``.ps1`` (UTF-8 С BOM: PowerShell 5.1 читает .ps1 без BOM как ANSI,
  кириллица ломает парсер — окно мгновенно закрывалось/чернело), запускаемым
  через ``powershell -File``. В начале окна печатается заголовок
  (``Write-Host``: агент, рабочая папка, статус) — чёрного экрана нет; после
  завершения процесса окно закрывается автоматически (успех) или удерживается
  открытым (``Read-Host`` при ошибке). Раннер параллельно читает те же новые
  строки из лога и отдаёт их в SSE-поток. Состояние окна управляется файлом-
  сентинелем ``<log>.exit`` (см. ``write_harness_sentinel``): «⏸ Пауза» пишет
  ``PAUSE:<nonce>`` — окно печатает разделитель и ПРОДОЛЖАЕТ стримить тот же
  лог (вопрос «Спросить» дописывается в него же через ``append_log``);
  «Остановить/Завершить» пишет ``STOP:<nonce>`` — окно закрывается сразу.
* ``harnessShowTerminal == false``: запуск через ``asyncio``-процесс PowerShell
  с построчным захватом ``stdout``/``stderr`` и поддержкой отмены.
* Watchdog (обе режима): если агент не выдаёт ни одной новой строки дольше
  ``HARNESS_STALL_TIMEOUT_SEC`` (420 с) или превышен общий лимит
  ``HARNESS_TOTAL_TIMEOUT_SEC`` (900 с), процесс принудительно завершается,
  а в поток отдаётся сообщение об обрыве по таймауту. Лимиты подняты под
  локальные reasoning-модели (Qwen4 в LM Studio может рассуждать минутами);
  дополнительно пресет opencode запускается с ``--thinking`` (стрим блоков
  размышлений в stdout — watchdog не срабатывает во время рассуждений) и
  ``--standalone`` (приватный сервер вместо фонового сервиса — генерация идёт
  в дочерних процессах обёртки, которые надёжно убиваются при отмене).
* Heartbeat-строки молчания: opencode 2.2.7 перед ПЕРВЫМ шагом модели может
  ждать десятки секунд (внутренний SSE-запрос ``GET /api/event`` к приватному
  серверу со span 51–154 с — замерено эмпирически; это НЕ медленный LM Studio
  (844 мс на тёплом запросе) и НЕ буферизация stdout (``--format json``
  флашится по событиям, но события приходят на границах частей — та же
  гранулярность, что у дефолтного формата)). Из-за этого карточка и окно
  терминала молчали минуты после заголовка. Раннер в паузе выводит служебную
  строку «⏳ …» (в терминальном режиме — прямо в лог-файл, поэтому её видят
  И окно, И SSE-карточка). Хартбиты не попадают в отчёт вывода агента
  (``is_heartbeat_line``) и НЕ сбрасывают stall-таймер watchdog.
* Обнаружение session_id opencode (steering «Вклиниться в агента»): для команд
  ``opencode run`` фоновая задача опрашивает общий SQLite opencode
  (``session_v2``: id/directory/time_created — строка появляется ~1 с после
  старта процесса) и зовёт ``session_callback(sid)``; роутер сохраняет sid и
  может продолжить ту же сессию вопросом через ``stream_harness(...,
  extra_args="-s <sid>")`` mid-run или после остановки/таймаута.
* ``kill_process_tree(pid)`` — публичный помощник принудительной зачистки
  дерева процессов (CIM-обход потомков + ``taskkill /F /T``): используется и
  раннером (watchdog/отмена), и роутером POST /cancel, чтобы кнопка
  «Остановить» убивала ВЕСЬ стек powershell → opencode → приватный сервер.
* Устойчивость к разрыву SSE-соединения: starlette 1.x отменяет задачу-хост
  стрима и anyio ПОВТОРНО доставляет CancelledError до завершения задачи —
  любой ``await`` в finally ловил вторую отмену и обрывал зачистку на полпути
  (opencode переживал отмену, замерено в E2E). Поэтому: (1) ``stream_harness``
  ждёт задачу накачки через ``asyncio.shield`` (внутреннюю задачу повторные
  отмены не достают); (2) оба внутренних стрима вызывают синхронный
  ``_kill_tree_nowait`` (``subprocess.Popen`` taskkill, ноль await'ов —
  отменить нечем) ПЕРЕД вежливым ``await _terminate_process``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote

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
# поток отдаётся сообщение об обрыве по таймауту. Лимиты подняты под локальные
# reasoning-модели: Qwen4 в LM Studio может молчать (рассуждать) минутами, а
# длинная генерация с инструментами легко превышает прежние 150/420 секунд.
HARNESS_STALL_TIMEOUT_SEC = 420.0
HARNESS_TOTAL_TIMEOUT_SEC = 900.0

# Сообщение об обрыве по таймауту (уходит и в SSE-поток, и в output харнеса).
HARNESS_TIMEOUT_MESSAGE = (
    "⏱ Обрыв по таймауту: CLI-агент не выдавал вывода дольше "
    f"{int(HARNESS_STALL_TIMEOUT_SEC)} секунд (или превышен общий лимит "
    f"{int(HARNESS_TOTAL_TIMEOUT_SEC)} секунд) — процесс принудительно завершён."
)

# Heartbeat-пауза молчания CLI-агента (секунды): пока агент не выдаёт вывода,
# раннер периодически печатает служебную строку «⏳ …» — карточка и окно
# терминала не выглядят «зависшими» во время внутренних пауз opencode (ожидание
# первого шага модели, долгие рассуждения, тихие файловые операции).
HARNESS_HEARTBEAT_INTERVAL_SEC = 20.0
HARNESS_HEARTBEAT_PREFIX = "⏳"

# ─── Обнаружение session_id opencode (steering «Вклиниться в агента») ────────
# opencode (даже с --standalone) пишет сессии в общий SQLite
# %USERPROFILE%\.local\share\opencode\opencode.db, таблица ``session_v2``:
# ``id`` вида «ses_…», ``directory`` с ПРЯМЫМИ слэшами, ``time_created`` — мс
# эпохи. Строка появляется ~1 с после старта процесса (замерено эмпирически) —
# этого достаточно, чтобы найти сессию запущенного харнеса и продолжить её
# вопросом через ``opencode run -s <session_id>`` mid-run или после остановки.
OPENCODE_DB_PATH = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
OPENCODE_SESSION_POLL_INTERVAL_SEC = 0.5
OPENCODE_SESSION_DISCOVERY_TIMEOUT_SEC = 180.0
# Команды, для которых имеет смысл искать сессию в БД opencode.
_OPENCODE_RUN_RE = re.compile(r"\bopencode\s+run\b", re.IGNORECASE)


def _heartbeat_line(silent_sec: float) -> str:
    """Служебная heartbeat-строка молчания (см. HARNESS_HEARTBEAT_INTERVAL_SEC)."""
    return (
        f"{HARNESS_HEARTBEAT_PREFIX} CLI-агент работает — "
        f"{int(silent_sec)} с без вывода (модель думает или готовит запрос)…"
    )


def is_heartbeat_line(line: str) -> bool:
    """True для служебной heartbeat-строки: такие строки показываются в UI, но
    НЕ включаются в отчёт вывода агента (``output`` харнеса, уходящий модели)."""
    return str(line).startswith(HARNESS_HEARTBEAT_PREFIX)


# ─── Сентинель состояния окна живого лога (<log>.exit) ───────────────────────
# Протокол состояний файла-сентинеля (читается tail-скриптом окна):
#   отсутствует          — агент работает, окно просто стримит лог;
#   ``PAUSE:<nonce>``    — «⏸ Пауза»: окно печатает жёлтый разделитель и
#                          ПРОДОЛЖАЕТ стримить тот же лог (диалог с агентом
#                          через «Спросить» дописывается в этот же файл);
#   ``STOP:<nonce>``     — «Остановить/Завершить»: окно печатает сообщение и
#                          закрывается сразу (~2 с), БЕЗ Read-Host;
#   ``<int>``            — legacy-завершение процесса: 0 → автозакрытие через
#                          3 с, ненулевой → красная ошибка + Read-Host.
# Nonce (мс эпохи) делает каждую запись уникальной: tail-скрипт печатает
# разделитель только при СМЕНЕ значения, поэтому повторная запись
# ``PAUSE:<новый nonce>`` после steering снова выводит разделитель в окно.


def write_harness_sentinel(exit_file: Path, state: str) -> None:
    """Пишет состояние сентинеля окна (``PAUSE:…``/``STOP:…``/код возврата).

    Best-effort: ошибки диска не должны ронять раннер/роутер."""
    with contextlib.suppress(OSError):
        exit_file.write_text(state, encoding="utf-8")


def read_harness_sentinel(exit_file: Path) -> str:
    """Читает состояние сентинеля окна; ``""`` — файла нет (агент работает).

    Значение может быть записано не полностью (write_text = truncate+write):
    вызывающий код должен сверять его регулярным выражением и при расхождении
    повторить чтение на следующем опросе."""
    try:
        return exit_file.read_text(encoding="utf-8").strip()
    except OSError:
        return ""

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


# Команда пресета/кастома «opencode run …» (с учётом opencode.exe на Windows).
_OPENCODE_RUN_RE = re.compile(r"(?i)^(\s*opencode(?:\.exe)?\s+run\b)")

# ─── opencode -m provider/model#variant: уровень мышления чата ────────────────
# Выбранный в чате thinking_level (канон NONE/LOW/MEDIUM/HIGH/EXTRA_HIGH)
# пробрасывается в запуск ``opencode run`` как вариант модели: off/low → low,
# high → high, xhigh → xhigh. Отдельного флага ``--variant`` в нашей версии
# opencode нет — вариант задаётся суффиксом ``#variant`` у ``-m/--model``
# (проверка в ``_ensure_opencode_flags``). Для не-opencode команд ничего не
# добавляется.
OPENCODE_VARIANT_BY_THINKING_LEVEL: dict[str, str] = {
    "NONE": "low",
    "LOW": "low",
    "MEDIUM": "medium",
    "HIGH": "high",
    "EXTRA_HIGH": "xhigh",
}
# Алиасы неканонических значений (имена уровней из API моделей: off/xhigh).
_THINKING_LEVEL_VARIANT_ALIASES = {"OFF": "NONE", "XHIGH": "EXTRA_HIGH"}


def opencode_variant_for_thinking_level(thinking_level: str | None) -> str | None:
    """Карта thinking_level чата в значение варианта модели (``#variant``).

    Возвращает ``None``, если уровень не задан или неизвестен — тогда суффикс
    ``#variant`` в командную строку НЕ добавляется (opencode работает со своим
    вариантом по умолчанию)."""
    text = str(thinking_level or "").strip().upper()
    if not text:
        return None
    text = _THINKING_LEVEL_VARIANT_ALIASES.get(text, text)
    return OPENCODE_VARIANT_BY_THINKING_LEVEL.get(text)


_MODEL_FLAG_RE = re.compile(r"(?<!\S)(--model|-m)(?:=|\s+)(\S+)")


def _read_opencode_model(workspace: str | None) -> str:
    """Читает базовую модель (``provider/model``) из opencode.json: сначала
    локальный конфиг workspace, затем глобальный. Пустая строка, если нигде
    не задана."""
    candidates = []
    if workspace:
        candidates.append(os.path.join(workspace, "opencode.json"))
    candidates.append(
        os.path.join(os.path.expanduser("~"), ".config", "opencode", "opencode.json")
    )
    for path in candidates:
        try:
            # utf-8-sig: opencode пишет opencode.json с BOM — обычный utf-8
            # на нём падает с JSONDecodeError.
            with open(path, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
            model = str(data.get("model") or "").strip()
            if model:
                return model
        except (OSError, ValueError):
            continue
    return ""


def _with_model_variant(model: str, variant: str) -> str:
    """``provider/model`` + ``#variant``; если вариант уже задан — заменяем его."""
    base = model.split("#", 1)[0]
    return f"{base}#{variant}"


def _ensure_opencode_flags(
    command: str, variant: str | None = None, workspace: str | None = None
) -> str:
    """Дописывает ``--standalone``, ``--thinking`` и (опционально) вариант
    мышления через ``-m provider/model#variant`` в команду ``opencode run``.

    Нужно и для дефолтных шаблонов, и для команд, уже сохранённых в
    settings.json до этого фикса:
    * ``--standalone`` — приватный сервер вместо фонового сервиса opencode:
      генерация выполняется в прямых дочерних процессах обёртки, которые
      ``taskkill /F /T`` надёжно убивает (фоновый opencode.exe переживал смерть
      обёртки и продолжал жечь токены в LM Studio после «Остановить»/таймаута);
    * ``--thinking`` — стримит блоки размышлений в stdout в реальном времени,
      чтобы watchdog не срабатывал во время долгого рассуждения локальной модели;
    * вариант мышления чата (low/high/xhigh) — отдельного флага ``--variant``
      в нашей версии opencode нет, он задаётся суффиксом ``#variant`` у
      ``-m/--model``: если флаг уже есть в команде — переписываем его значение,
      иначе читаем базовую модель из локального/глобального opencode.json.
    Флаги вставляются сразу после ``run``, до аргумента-промпта."""
    match = _OPENCODE_RUN_RE.match(command)
    if not match:
        return command
    head, rest = command[: match.end()], command[match.end():]
    if variant and "--variant" not in rest:
        flag_match = _MODEL_FLAG_RE.search(rest)
        if flag_match:
            # Свой -m/--model в команде: заменяем/дописываем #variant у значения.
            new_value = _with_model_variant(flag_match.group(2), variant)
            rest = rest[: flag_match.start(2)] + new_value + rest[flag_match.end(2) :]
        else:
            model = _read_opencode_model(workspace)
            if model:
                head += f' -m "{_with_model_variant(model, variant)}"'
    for flag in ("--standalone", "--thinking"):
        if flag not in rest:
            head += f" {flag}"
    return head + rest


def resolve_harness_command(
    settings: dict[str, Any],
    prompt_token: str,
    thinking_level: str | None = None,
    workspace: str | None = None,
) -> str:
    """Собирает командную строку из пресета/кастомной команды, подставляя
    ``{prompt}`` в шаблон.

    ``prompt_token`` — НЕ сам текст промпта, а токен-ссылка на него (например
    переменная PowerShell ``$prompt``, содержимое которой читается из
    временного UTF-8 файла). Прямая подстановка многострочного текста с
    кавычками ломает парсер PowerShell/cmd, поэтому промпт передаётся файлом.

    ``thinking_level`` — уровень мышления чата (NONE/LOW/MEDIUM/HIGH/
    EXTRA_HIGH): для opencode-основанных команд подставляется вариант модели
    через ``-m provider/model#variant`` (см. ``opencode_variant_for_thinking_level``);
    для остальных пресетов игнорируется.

    ``workspace`` — папка workspace чата: в ней первым ищется opencode.json с
    базовой моделью для суффикса ``#variant``."""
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
    variant = opencode_variant_for_thinking_level(thinking_level)
    return _ensure_opencode_flags(
        template.replace("{prompt}", prompt_token), variant=variant, workspace=workspace
    )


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


# PowerShell-скрипт надёжной зачистки дерева процессов на Windows:
# 1) рекурсивно обходит ВСЕХ потомков root по Win32_Process.ParentProcessId
#    (CIM) и убивает каждого Stop-Process -Force — taskkill /F /T по одному
#    корню может промахнуться по потомку, который к моменту смерти обёртки
#    уже был репарентирован (отвязался от дерева);
# 2) затем taskkill /F /T /PID для корня — страховка на случай, если CIM
#    недоступен или обход не успел.
_KILL_TREE_PS_TEMPLATE = (
    "$root = {pid};"
    "$seen = @{{}};"
    "$queue = New-Object System.Collections.Queue;"
    "[void]$queue.Enqueue([int]$root);"
    "while ($queue.Count -gt 0) {{"
    "  $p = [int]$queue.Dequeue();"
    "  if ($seen.ContainsKey($p)) {{ continue }};"
    "  $seen[$p] = $true;"
    "  try {{ Get-CimInstance Win32_Process -Filter \"ParentProcessId=$p\" "
    "-ErrorAction SilentlyContinue | ForEach-Object {{ [void]$queue.Enqueue([int]$_.ProcessId) }} }} catch {{}}"
    "}};"
    "foreach ($p in @($seen.Keys)) {{"
    "  if ($p -ne $root) {{ Stop-Process -Id $p -Force -ErrorAction SilentlyContinue }}"
    "}};"
    "taskkill /F /T /PID $root 2>$null | Out-Null"
)


async def kill_process_tree(pid: int | None) -> bool:
    """Принудительно убивает дерево процессов с корнем ``pid`` (Windows).

    Двухступенчатая зачистка (см. ``_KILL_TREE_PS_TEMPLATE``): рекурсивный обход
    ВСЕХ потомков через CIM (``Win32_Process.ParentProcessId`` — поле сохраняет
    исходного родителя даже после репарентации, поэтому отвязанные наследники
    находятся и после смерти обёртки) + ``taskkill /F /T`` для корня как
    страховка. Возвращает True, если хотя бы одна команда зачистки выполнена.

    Используется и раннером (watchdog/отмена через ``_terminate_process``), и
    роутером POST /cancel: кнопка «Остановить» обязана убивать ВЕСЬ стек
    powershell-обёртка → opencode.exe → приватный сервер, а не только корень."""
    if not pid:
        return False
    killed = False
    if IS_WINDOWS:
        # Ступень 1: CIM-обход потомков + Stop-Process одним вызовом PowerShell.
        with contextlib.suppress(Exception):
            killer = await asyncio.create_subprocess_exec(
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                _KILL_TREE_PS_TEMPLATE.format(pid=pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            with contextlib.suppress(Exception):
                await asyncio.wait_for(killer.wait(), timeout=20)
            killed = True
        # Ступень 2: прямой taskkill /F /T — если PowerShell не успел/не смог.
        with contextlib.suppress(Exception):
            fallback = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            with contextlib.suppress(Exception):
                await asyncio.wait_for(fallback.wait(), timeout=10)
    return killed


# Ссылки на фоновые задачи (см. ``_kill_tree_nowait``/shield в ``stream_harness``):
# голый ``asyncio.create_task`` без сохранённой ссылки может быть собран сборщиком
# мусора посреди выполнения — храним задачу, пока она не завершится.
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _kill_tree_nowait(pid: int | None) -> None:
    """Синхронный fire-and-forget ``taskkill /F /T`` — УБИВАЕТ ДЕРЕВО НЕМЕДЛЕННО.

    Ключевое отличие от ``kill_process_tree``: здесь НЕТ ни одного ``await``,
    поэтому вызов НЕПРЕРЫВЕН. Это спасает при разрыве SSE-соединения:
    starlette 1.x отменяет задачу-хост генератора и anyio ПОВТОРНО доставляет
    CancelledError, пока задача не завершится — любой ``await`` внутри finally
    (в т.ч. ``create_subprocess_exec`` в ``kill_process_tree``) ловит вторую
    отмену и убивает зачистку на полпути, оставляя opencode живым (замерено
    в E2E: дерево wrapper→opencode→private-server переживало отмену).
    ``subprocess.Popen`` стартует taskkill в том же кадре синхронно — отменить
    его нечем; сам taskkill доходит до дерева гарантированно.

    Вызывается ПЕРЕД вежливым ``await _terminate_process(proc)`` в finally
    обоих режимов стриминга как «страховка с гарантией срабатывания»."""
    if not pid or not IS_WINDOWS:
        return
    creationflags = 0
    if IS_WINDOWS:
        # CREATE_NO_WINDOW — не мигать консолью фонового сервера.
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError:
        return
    # Задача-хвост: дождаться завершения taskkill и убрать из реестра ссылок.
    def _reap(task: asyncio.Task[Any]) -> None:
        _BACKGROUND_TASKS.discard(task)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Нет запущенного цикла (неожиданно) — процесс сам отработает в фоне.
        return
    task = loop.create_task(_wait_and_reap(proc))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_reap)


async def _wait_and_reap(proc: "subprocess.Popen[bytes]") -> None:
    """Ждём завершения уже запущенного taskkill (без блокировки цикла)."""
    while proc.poll() is None:
        await asyncio.sleep(0.5)


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    """Принудительно завершает процесс CLI-агента (watchdog / отмена).

    На Windows — полная зачистка дерева через ``kill_process_tree`` (CIM-обход
    потомков + ``taskkill /F /T``), чтобы отвязанный дочерний opencode.exe НЕ
    переживал запуск и GPU освобождался мгновенно, затем ``proc.kill()``.

    Дополнительно пресет opencode запускается с ``--standalone`` (приватный
    сервер вместо фонового сервиса), поэтому генерация идёт в прямых дочерних
    процессах обёртки, которые зачистка гарантированно находит."""
    if proc.returncode is not None:
        return
    if IS_WINDOWS and proc.pid:
        await kill_process_tree(proc.pid)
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
        # Heartbeat молчания: readline блокируется до первой строки, а opencode
        # может ждать десятки секунд перед первым шагом модели — wait_for с
        # таймером хартбита даёт поток служебных строк «⏳ …» вместо мёртвой
        # тишины. Отмена readline буфер не теряет: StreamReader отдаёт данные
        # только когда строка дописана целиком, остаток копится в буфере.
        last_output_at = time.monotonic()
        next_heartbeat_at = last_output_at + HARNESS_HEARTBEAT_INTERVAL_SEC
        while True:
            timeout = max(0.5, next_heartbeat_at - time.monotonic())
            try:
                line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=timeout
                )
            except asyncio.TimeoutError:
                yield _heartbeat_line(time.monotonic() - last_output_at)
                next_heartbeat_at = time.monotonic() + HARNESS_HEARTBEAT_INTERVAL_SEC
                continue
            if not line:
                break
            last_output_at = time.monotonic()
            next_heartbeat_at = last_output_at + HARNESS_HEARTBEAT_INTERVAL_SEC
            yield _strip_ansi(line.decode("utf-8", errors="replace").rstrip("\r\n"))
        await proc.wait()
    finally:
        # Отмена (watchdog-таймер stream_harness или закрытие потребителя):
        # процесс агента убивается вместе с деревом, иначе PowerShell-обёртка
        # и её дочерний CLI останутся висеть. Синхронный taskkill — ПЕРВЫМ
        # делом (непрерываем повторными отменами при разрыве SSE), затем
        # очистка watcher'а и вежливый terminate под защитой от CancelledError.
        _kill_tree_nowait(proc.pid)
        if watcher is not None:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        try:
            await _terminate_process(proc)
        except (asyncio.CancelledError, Exception):
            pass


# ─── Видимый терминал (Windows): фоновый агент + живое окно tail-скрипта ─────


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


def _write_tail_script(log_file: Path, exit_file: Path, workspace: Path, agent_name: str) -> Path:
    """Пишет рядом с логом скрипт ``.ps1`` видимого окна «живого лога».

    Окно НЕ запускает агента само (иначе opencode/конвейер перехватывает буфер
    экрана и окно выглядит чёрным): оно только инкрементально стримит UTF-8
    лог-файл в консоль (явный ``FileStream`` с ``FileShare.ReadWrite`` + сдвиг
    смещения по последнему переводу строки — без ``Start-Job``/``Get-Content
    -Wait``, которые были медленнее и ломались). ВАЖНО (замерено эмпирически):
    ``[System.IO.File]::ReadAllText`` открывает файл с ``FileShare.Read`` и
    КАЖДЫЙ раз падает с ``IOException`` («файл используется другим процессом»),
    пока раннер держит лог открытым для записи агента — из-за ``SilentlyContinue``
    окно молчало и показывало всё пачкой только после завершения процесса.

    Конечный автомат состояний файла-сентинеля ``<log>.exit`` (см. протокол у
    ``write_harness_sentinel``):
      * сентинель нет / не распознан — окно стримит лог и продолжает опрос
        (нечёткое/частичное содержимое игнорируется: write_text может быть
        прочитан на середине записи);
      * ``PAUSE:<nonce>`` — жёлтый разделитель «Пауза: ожидание вопроса…»
        ОДИН раз на каждое новое значение; окно ПРОДОЛЖАЕТ стримить тот же лог
        (steering-вопрос и ответ агента дописываются в него же);
      * ``STOP:<nonce>`` — сообщение + закрытие через ~2 с, БЕЗ Read-Host;
      * ``<int>`` — legacy: долив хвоста, автозакрытие (0) либо красная ошибка
        + ``Read-Host`` (ненулевой код — настоящая ошибка агента).
    При закрытии окно само удаляет лог, сентинель и свой скрипт.

    Кодировка — UTF-8 С BOM (``utf-8-sig``): PowerShell 5.1 читает .ps1 без BOM
    как ANSI (windows-1251), кириллица в заголовках превращается в кракозябры и
    рвёт строковые литералы (ParserError → окно мгновенно закрывалось)."""
    safe_log = _ps_quote(log_file)
    safe_exit = _ps_quote(exit_file)
    safe_workspace = _ps_quote(workspace)
    safe_agent = str(agent_name or "CLI-агент").replace("'", "''")
    script = (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        "chcp 65001 > $null\n"
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()\n"
        f"$logFile = '{safe_log}'\n"
        f"$exitFile = '{safe_exit}'\n"
        "function Read-LogText {\n"
        "    # FileStream с FileShare.ReadWrite — единственный способ читать лог,\n"
        "    # пока агент держит его открытым для записи (ReadAllText падает).\n"
        "    try {\n"
        "        $fs = [System.IO.File]::Open($logFile, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)\n"
        "        $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)\n"
        "        $t = $sr.ReadToEnd()\n"
        "        $sr.Close(); $fs.Close()\n"
        "        return $t\n"
        "    } catch { return '' }\n"
        "}\n"
        "function Print-NewLines {\n"
        "    # Печатает только ЗАВЕРШЁННЫЕ строки (до последнего \\n): недописанная\n"
        "    # строка подождёт следующего опроса — иначе рваный вывод при записи.\n"
        "    param([string]$text, [ref]$offsetRef)\n"
        "    if ($text.Length -le $offsetRef.Value) { return }\n"
        "    $new = $text.Substring($offsetRef.Value)\n"
        "    $cut = $new.LastIndexOf([char]10)\n"
        "    if ($cut -lt 0) { return }\n"
        "    $complete = $new.Substring(0, $cut + 1)\n"
        "    $offsetRef.Value = $text.Length - $new.Substring($cut + 1).Length\n"
        "    foreach ($line in ($complete -split \"`r?`n\")) {\n"
        "        if ($line.Trim()) { Write-Host ($line -replace '\\x1b\\[[0-9;]*[a-zA-Z]', '') }\n"
        "    }\n"
        "}\n"
        "function Flush-LogTail {\n"
        "    # Дочитывает лог ПОЛНОСТЬЮ (включая недописанную строку) — финальный долив.\n"
        "    param([ref]$offsetRef)\n"
        "    $text = Read-LogText\n"
        "    if ($text.Length -gt $offsetRef.Value) {\n"
        "        foreach ($line in ($text.Substring($offsetRef.Value) -split \"`r?`n\")) {\n"
        "            if ($line.Trim()) { Write-Host ($line -replace '\\x1b\\[[0-9;]*[a-zA-Z]', '') }\n"
        "        }\n"
        "    }\n"
        "}\n"
        "function Close-Window {\n"
        "    # Самоочистка: лог, сентинель и скрипт удаляет само окно.\n"
        "    Remove-Item -LiteralPath $logFile, $exitFile -Force\n"
        "    Remove-Item -LiteralPath $PSCommandPath -Force\n"
        "}\n"
        f"Write-Host '=== {safe_agent} — Local-AI-Studio ===' -ForegroundColor Cyan\n"
        f"Write-Host ('Рабочая папка: {safe_workspace}')\n"
        "Write-Host 'Живой лог CLI-агента — строки появляются в реальном времени.'\n"
        "$offset = 0\n"
        "$lastSentinel = ''\n"
        "while ($true) {\n"
        "    $text = Read-LogText\n"
        "    Print-NewLines $text ([ref]$offset)\n"
        "    # Сентинель состояния окна: строгое сопоставление — частичная запись\n"
        "    # (write_text = truncate+write) или мусорное содержимое игнорируются,\n"
        "    # состояние перечитается на следующем опросе.\n"
        "    $state = ''\n"
        "    if (Test-Path -LiteralPath $exitFile) {\n"
        "        try { $state = ([System.IO.File]::ReadAllText($exitFile)).Trim() } catch { $state = '' }\n"
        "    }\n"
        "    if ($state -match '^PAUSE:\\d+$') {\n"
        "        if ($state -ne $lastSentinel) {\n"
        "            $lastSentinel = $state\n"
        "            Write-Host ''\n"
        "            Write-Host '--- [Пауза: ожидание вопроса пользователя...] ---' -ForegroundColor Yellow\n"
        "            Write-Host 'Окно остаётся открытым: вопрос и ответ агента продолжатся в этом же логе.' -ForegroundColor Yellow\n"
        "        }\n"
        "        Start-Sleep -Milliseconds 300\n"
        "        continue\n"
        "    }\n"
        "    if ($state -match '^STOP:\\d+$') {\n"
        "        Flush-LogTail ([ref]$offset)\n"
        "        Write-Host ''\n"
        "        Write-Host 'Остановлено пользователем. Окно закрывается.' -ForegroundColor Red\n"
        "        Start-Sleep -Seconds 2\n"
        "        Close-Window\n"
        "        break\n"
        "    }\n"
        "    if ($state -match '^\\d+$') {\n"
        "        Flush-LogTail ([ref]$offset)\n"
        "        if ($state -ne '0') {\n"
        "            Write-Host ('CLI-агент завершился с ошибкой (код ' + $state + ').') -ForegroundColor Red\n"
        "            Read-Host 'Нажмите Enter, чтобы закрыть окно'\n"
        "        } else {\n"
        "            Write-Host 'Готово. Окно закроется автоматически через 2 секунды.' -ForegroundColor Green\n"
        "            Start-Sleep -Seconds 2\n"
        "        }\n"
        "        Close-Window\n"
        "        break\n"
        "    }\n"
        "    Start-Sleep -Milliseconds 300\n"
        "}\n"
    )
    script_path = log_file.with_name(log_file.name + ".tail.ps1")
    script_path.write_text(script, encoding="utf-8-sig", newline="\r\n")
    return script_path


def _build_tail_launcher(script_path: Path) -> list[str]:
    """argv обёртки, которая ОТКРЫВАЕТ видимое окно живого лога (Windows 11).

    Гарантированно работающий способ (проверено эмпирически из фонового сервера
    без видимой консоли): ``powershell -Command "Start-Process conhost.exe …"``.
    Прямой ``CreateProcess`` для ``conhost.exe`` (даже с CREATE_NEW_CONSOLE)
    убивается мгновенно — окна нет; ``powershell.exe`` с CREATE_NEW_CONSOLE
    даёт консоль без видимого окна; ``cmd /c start`` окно не создаёт. Только
    ``Start-Process`` внутри powershell создаёт нативное окно классического
    хоста консоли (ConsoleWindowClass), где ``Write-Host`` рисует текст.

    Скрипт передаётся через ``-File`` (не ``-Command``): длинная команда с
    кавычками/кириллицей в ``-Command`` ломается на цитировании, а .ps1 уже
    записан в UTF-8 с BOM. Путь экранируется двойными кавычками — выживает
    даже при пробелах в пути."""
    quoted = str(script_path).replace("'", "''")
    wrapper = (
        "Start-Process -FilePath 'conhost.exe' -ArgumentList "
        f"'powershell','-NoProfile','-ExecutionPolicy','Bypass','-File','\"{quoted}\"'"
    )
    return [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        wrapper,
    ]


async def _stream_with_terminal(
    command: str,
    prompt_file: Path,
    workspace: Path,
    cancel_event: asyncio.Event | None,
    agent_name: str = "CLI-агент",
    process_callback: Callable[[int], None] | None = None,
    window_callback: Callable[[Path, Path], None] | None = None,
) -> AsyncIterator[str]:
    """Настоящее живое окно логов на ПК (Windows).

    Процесс CLI-агента запускается В ФОНЕ (скрыто), а его stdout+stderr пишутся
    напрямую в UTF-8 лог-файл — никакого чёрного экрана с перехваченным буфером.
    Параллельно открывается видимое окно консоли (``Start-Process conhost.exe``
    внутри powershell-обёртки — единственный способ, гарантированно создающий
    окно из фонового сервера без видимой консоли), которое инкрементально
    стримит этот лог скриптом ``.ps1`` (UTF-8 с BOM, см. ``_write_tail_script``):
    заголовок через ``Write-Host``, строки в реальном времени, автозакрытие после
    успеха или пауза ``Read-Host`` при ошибке.

    Раннер параллельно читает те же новые строки из лога и отдаёт их в
    SSE-поток. После завершения процесса пишется файл-сентинель с кодом возврата,
    дочитывается остаток лога, временные файлы удаляются.

    ``window_callback(log_file, exit_file)`` — зовётся сразу после успешного
    запуска окна: роутер регистрирует окно в реестре чата (пауза/стоп пишут
    состояния сентинеля напрямую). Код возврата пишется в сентинель ТОЛЬКО если
    он ещё пуст: маркеры ``PAUSE:``/``STOP:``, выставленные роутером до убийства
    дерева, не перезаписываются."""
    fd, log_path = tempfile.mkstemp(prefix="las-harness-", suffix=".log")
    os.close(fd)
    log_file = Path(log_path)
    exit_file = log_file.with_name(log_file.name + ".exit")
    # Лог-файл гарантированно существует ДО запуска окна tail-скрипта:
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

        # 2) Видимое окно живого лога (инкрементальный tail того же файла).
        #    ВАЖНО (Windows 11, проверено эмпирически): окно открывается через
        #    powershell-обёртку командой ``Start-Process conhost.exe powershell
        #    -File <script.ps1>``. Прямой CreateProcess для conhost.exe из
        #    фонового сервера убивается мгновенно (окна нет вообще), powershell
        #    с CREATE_NEW_CONSOLE даёт невидимую консоль, cmd /c start окна не
        #    создаёт — только Start-Process создаёт нативное окно классического
        #    хоста консоли. Скрипт .ps1 записан в UTF-8 С BOM (без BOM PowerShell
        #    5.1 читает его как ANSI и падает на кириллице с ParserError).
        tail_proc: asyncio.subprocess.Process | None = None
        script_path: Path | None = None
        if IS_WINDOWS:
            try:
                script_path = _write_tail_script(log_file, exit_file, workspace, agent_name)
                tail_proc = await asyncio.create_subprocess_exec(
                    *_build_tail_launcher(script_path),
                    cwd=str(workspace),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
                tail_launched = True
                # Реестр окон чата (chats.py): лог + сентинель этого окна —
                # «⏸ Пауза»/«Завершить» пишут состояния сентинеля напрямую.
                if window_callback is not None:
                    try:
                        window_callback(log_file, exit_file)
                    except Exception:  # noqa: BLE001 — сбой реестра не роняет стрим
                        pass
            except OSError:
                # Окно не открылось — лог всё равно уходит в SSE-поток.
                tail_proc = None

        offset = 0
        # Heartbeat молчания: пока агент не выдаёт строк дольше
        # HARNESS_HEARTBEAT_INTERVAL_SEC, раннер дописывает служебную строку
        # «⏳ …» ПРЯМО В ЛОГ-ФАЙЛ — её одновременно видят и видимое окно
        # (tail-скрипт инкрементально читает лог), и SSE-карточка (раннер
        # перечитывает те же новые строки). Отдельный append-дескриптор не
        # мешает дочернему процессу писать в свой унаследованный хендл.
        last_output_at = time.monotonic()
        next_heartbeat_at = last_output_at + HARNESS_HEARTBEAT_INTERVAL_SEC
        hb_handle = None
        try:
            while True:
                new_lines, offset = _read_new_lines(log_file, offset)
                for line in new_lines:
                    yield line
                # Хартбиты, прочитанные обратно из лога, НЕ сбрасывают таймер
                # молчания — иначе следующий хартбит пришёл бы через 0.25 с.
                # Реальный вывод СБРАСЫВАЕТ оба таймера: без сброса
                # next_heartbeat_at «застаревший» хартбит срабатывал бы сразу
                # после вывода («⏳ … 0 с без вывода») и ПРЕРЫВАЛ запись агента
                # в лог-файл (два писателя с рассинхронизированной позицией
                # затирали друг друга — замерено в E2E: обрывки строк).
                if any(not is_heartbeat_line(line) for line in new_lines):
                    last_output_at = time.monotonic()
                    next_heartbeat_at = last_output_at + HARNESS_HEARTBEAT_INTERVAL_SEC
                if waiter.done():
                    # Процесс завершился: дочитываем остаток лога и выходим.
                    new_lines, offset = _read_new_lines(log_file, offset)
                    for line in new_lines:
                        yield line
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break
                now = time.monotonic()
                if now >= next_heartbeat_at:
                    try:
                        if hb_handle is None:
                            hb_handle = log_file.open("ab", buffering=0)
                        hb_handle.write(
                            (_heartbeat_line(now - last_output_at) + "\n").encode("utf-8")
                        )
                    except OSError:
                        pass
                    next_heartbeat_at = now + HARNESS_HEARTBEAT_INTERVAL_SEC
                await asyncio.sleep(LOG_POLL_INTERVAL)
        finally:
            if hb_handle is not None:
                with contextlib.suppress(OSError):
                    hb_handle.close()
            # Отмена (cancel_event / watchdog) или закрытие потребителя: убиваем
            # ВЕСЬ ДЕРЕВО процессов CLI-агента. Сначала синхронный fire-and-forget
            # taskkill (без await — его не прервёт повторная доставка
            # CancelledError при разрыве SSE-соединения), затем вежливый
            # ``_terminate_process`` под защитой от отмены.
            _kill_tree_nowait(proc.pid)
            try:
                await _terminate_process(proc)
            except (asyncio.CancelledError, Exception):
                pass
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await waiter
            # Сентинель с кодом возврата: видимое окно по нему закрывается/жмёт паузу.
            # ВАЖНО: если роутер уже выставил PAUSE:/STOP: (пауза или «Завершить»
            # пишут маркер ДО убийства дерева) — НЕ перезаписываем: окно живёт по
            # своему состоянию (PAUSE продолжает стримить лог, STOP закрывается).
            exit_code = proc.returncode if proc.returncode is not None else -1
            if not read_harness_sentinel(exit_file):
                with contextlib.suppress(OSError):
                    exit_file.write_text(str(exit_code), encoding="utf-8")
            # Очистка: если окно живого лога открыто, оно само дочитает лог и
            # удалит лог, сентинель и свой .ps1 (после Read-Host при ошибке —
            # когда пользователь закроет окно). Раннер НЕ удаляет лог сразу:
            # unlink в момент опроса окна ловил PermissionError (окно читает
            # файл каждые 300 мс), а окно могло потерять хвост лога. Раннер
            # подчищает осколки best-effort только когда окна нет.
            if not tail_launched:
                with contextlib.suppress(OSError):
                    log_file.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    exit_file.unlink(missing_ok=True)
            if script_path is not None:
                # Скрипт PowerShell уже загружен в память окна — удалять безопасно;
                # спасает, если окно было убито до самоудаления.
                with contextlib.suppress(OSError):
                    script_path.unlink(missing_ok=True)


# ─── Обнаружение session_id opencode ─────────────────────────────────────────


async def _stream_append_log(
    command: str,
    prompt_file: Path,
    workspace: Path,
    cancel_event: asyncio.Event | None,
    log_file: Path,
    process_callback: Callable[[int], None] | None = None,
    steer_question: str | None = None,
) -> AsyncIterator[str]:
    """Steering-режим «в тот же лог»: вывод агента дописывается в СУЩЕСТВУЮЩИЙ
    файл живого окна (пауза «⏸» + «Спросить»).

    Отличия от ``_stream_with_terminal``:
      * заголовок вопроса пишется в лог ПЕРЕД стартом процесса — окно сразу
        показывает, что началось продолжение диалога; если передан
        ``steer_question`` (сырой текст вопроса БЕЗ служебной пометки режима),
        он дописывается строкой под заголовком — в окне виден сам вопрос;
      * НОВОЕ окно не открывается и сентинель НЕ пишется (состоянием окна
        управляет роутер: после steering он возвращает ``PAUSE:<новый nonce>``);
      * чтение лога начинается со смещения ПОСЛЕ заголовка — строки, напечатанные
        до паузы, не дублируются;
      * хартбиты молчания сохраняются (окно и SSE-карточка не выглядят «зависшими»)."""
    header = "--- [Вопрос пользователя] ---\n"
    question_text = str(steer_question or "").strip()
    if question_text:
        header += f"{question_text}\n"
    with log_file.open("ab", buffering=0) as handle:
        handle.write(header.encode("utf-8"))
    # Смещение = размер лога после заголовка: окно и раннер читают только НОВОЕ.
    offset = log_file.stat().st_size
    with log_file.open("ab", buffering=0) as log_handle:
        proc = await asyncio.create_subprocess_exec(
            *_run_argv(command, prompt_file),
            cwd=str(workspace),
            stdout=log_handle,
            stderr=asyncio.subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        if process_callback is not None and proc.pid:
            process_callback(proc.pid)
        waiter = asyncio.create_task(proc.wait())
        last_output_at = time.monotonic()
        next_heartbeat_at = last_output_at + HARNESS_HEARTBEAT_INTERVAL_SEC
        hb_handle = None
        try:
            while True:
                new_lines, offset = _read_new_lines(log_file, offset)
                for line in new_lines:
                    yield line
                if any(not is_heartbeat_line(line) for line in new_lines):
                    last_output_at = time.monotonic()
                    next_heartbeat_at = last_output_at + HARNESS_HEARTBEAT_INTERVAL_SEC
                if waiter.done():
                    new_lines, offset = _read_new_lines(log_file, offset)
                    for line in new_lines:
                        yield line
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break
                now = time.monotonic()
                if now >= next_heartbeat_at:
                    try:
                        if hb_handle is None:
                            hb_handle = log_file.open("ab", buffering=0)
                        hb_handle.write(
                            (_heartbeat_line(now - last_output_at) + "\n").encode("utf-8")
                        )
                    except OSError:
                        pass
                    next_heartbeat_at = now + HARNESS_HEARTBEAT_INTERVAL_SEC
                await asyncio.sleep(LOG_POLL_INTERVAL)
        finally:
            if hb_handle is not None:
                with contextlib.suppress(OSError):
                    hb_handle.close()
            # Отмена/закрытие потребителя: убиваем дерево процесса steering-агента.
            _kill_tree_nowait(proc.pid)
            try:
                await _terminate_process(proc)
            except (asyncio.CancelledError, Exception):
                pass
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await waiter


def find_opencode_session(directory: str | Path, since_ms: float) -> str | None:
    """Ищет session_id opencode, созданную в ``directory`` не раньше ``since_ms``.

    Читает общий SQLite opencode (``OPENCODE_DB_PATH``, таблица ``session_v2``)
    в режиме ``mode=ro`` — чужую БД не блокируем и не пишем. Критерий: каталог
    совпадает (нормализуем слэши и регистр: в БД они ПРЯМЫЕ, у нас обратные)
    и ``time_created >= since_ms``; из совпадений берём самую свежую.
    Возвращает id вида ``ses_…`` или ``None``."""
    db = OPENCODE_DB_PATH
    if not db.exists():
        return None
    target = str(directory).replace("\\", "/").rstrip("/").lower()
    try:
        uri = "file:" + quote(str(db).replace("\\", "/")) + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
    except (OSError, sqlite3.Error):
        return None
    try:
        rows = con.execute(
            "SELECT id, directory FROM session_v2 "
            "WHERE time_created >= ? ORDER BY time_created DESC LIMIT 20",
            (int(since_ms),),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    for sid, dir_path in rows:
        if str(dir_path or "").replace("\\", "/").rstrip("/").lower() == target:
            return str(sid)
    return None


async def _discover_opencode_session(
    directory: Path, start_ms: float, callback: Callable[[str], None]
) -> None:
    """Фоновый опрос БД opencode: как только сессия появится — зовём ``callback``.

    Запускается из ``stream_harness`` только для команд ``opencode run``;
    живёт максимум ``OPENCODE_SESSION_DISCOVERY_TIMEOUT_SEC`` (если агент не
    создал сессию — например, упал на старте — опрос прекращается)."""
    deadline = time.monotonic() + OPENCODE_SESSION_DISCOVERY_TIMEOUT_SEC
    while time.monotonic() < deadline:
        sid = await asyncio.to_thread(find_opencode_session, directory, start_ms)
        if sid:
            callback(sid)
            return
        await asyncio.sleep(OPENCODE_SESSION_POLL_INTERVAL_SEC)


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
    session_callback: Callable[[str], None] | None = None,
    extra_args: str | None = None,
    window_callback: Callable[[Path, Path], None] | None = None,
    append_log: Path | None = None,
    thinking_level: str | None = None,
    steer_question: str | None = None,
) -> AsyncIterator[str]:
    """Потоковый запуск CLI-агента в ``workspace_dir``: даёт строки вывода
    (stdout+stderr) по мере появления.

    Бросает ``HarnessError`` при отказе в запуске (гость, пустая/защищённая
    папка, неизвестный пресет, пустой промпт).

    ``thinking_level`` — уровень мышления чата: для opencode-основанных команд
    подставляется вариант модели через ``-m provider/model#variant`` в запуск
    ``opencode run`` (steering-вопросы всегда используют ``LOW`` → ``#low``).

    ``session_callback(sid)`` — колбэк обнаружения session_id opencode: для
    команд ``opencode run`` фоновая задача опрашивает БД opencode и зовёт его,
    как только появится сессия этого запуска (для steering «Вклиниться в агента»).

    ``extra_args`` — дополнительные аргументы командной строки, дописываемые к
    разрешённой команде (steering-запуск использует ``-s <session_id>``).

    ``window_callback(log_file, exit_file)`` — зовётся после открытия видимого
    окна живого лога (реестр окон чата в роутере: пауза/стоп пишут состояния
    сентинеля напрямую).

    ``append_log`` — steering-режим «в тот же лог» (пауза + «Спросить»): вывод
    агента дописывается в этот файл вместо открытия нового окна; сентинель не
    пишется. Игнорирует ``harnessShowTerminal``.

    ``steer_question`` — сырой текст steering-вопроса (без служебной пометки
    режима): пишется строкой под заголовком «--- [Вопрос пользователя] ---» в
    лог ``append_log``, чтобы в окне терминала был виден сам вопрос.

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
            if append_log is not None:
                # Steering «в тот же лог» (пауза + «Спросить»): без нового окна.
                inner = _stream_append_log(
                    command,
                    prompt_file,
                    workspace,
                    cancel_event,
                    append_log,
                    process_callback,
                    steer_question=steer_question,
                )
            elif show_terminal and IS_WINDOWS:
                inner = _stream_with_terminal(
                    command,
                    prompt_file,
                    workspace,
                    cancel_event,
                    agent_name=str(current.get("harnessPreset") or "").strip() or "CLI-агент",
                    process_callback=process_callback,
                    window_callback=window_callback,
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
        command = resolve_harness_command(
            current, "$prompt", thinking_level=thinking_level, workspace=str(workspace)
        )
    except HarnessError:
        with contextlib.suppress(OSError):
            prompt_file.unlink(missing_ok=True)
        raise
    # Steering-запуск продолжает существующую сессию: `-s <session_id>` дописывается
    # в конец команды (sid — только [A-Za-z0-9_], кавычки не нужны).
    extra = str(extra_args or "").strip()
    if extra:
        command = f"{command} {extra}"

    # Обнаружение session_id opencode: фоновый опрос БД, колбэк — синхронный.
    discover_task: asyncio.Task[None] | None = None
    if session_callback is not None and _OPENCODE_RUN_RE.search(command):
        start_ms = time.time() * 1000.0
        discover_task = asyncio.create_task(
            _discover_opencode_session(workspace, start_ms, session_callback)
        )
        # Реестр фоновых задач: как и pump_task, защита от сборки мусора при
        # разрыве соединения хоста-генератора.
        _BACKGROUND_TASKS.add(discover_task)
        discover_task.add_done_callback(_BACKGROUND_TASKS.discard)

    pump_task = asyncio.create_task(_pump())
    # Ссылка в реестре фоновых задач: если хост-генератор будет уничтожен
    # после разрыва соединения, у pump_task не останется других ссылок —
    # без этой записи задачу мог бы собрать сборщик мусора посреди зачистки.
    _BACKGROUND_TASKS.add(pump_task)
    pump_task.add_done_callback(_BACKGROUND_TASKS.discard)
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
            # Хартбиты — служебные строки самого раннера, а не вывод агента:
            # НЕ сбрасывают stall-таймер (иначе зависший агент жил бы весь
            # общий лимит вместо HARNESS_STALL_TIMEOUT_SEC).
            if not is_heartbeat_line(str(item)):
                last_line_at = time.monotonic()
            yield item
    finally:
        # Задача обнаружения сессии больше не нужна: отменяем без await (она
        # спит в asyncio.sleep и умрёт на следующей итерации; реестр
        # _BACKGROUND_TASKS удерживает ссылку до завершения).
        if discover_task is not None and not discover_task.done():
            discover_task.cancel()
        # Отмена задачи накачки проталкивает CancelledError во внутренний
        # генератор — его finally убивает процесс CLI-агента.
        #
        # ВАЖНО (shield): при разрыве SSE-соединения starlette 1.x отменяет
        # задачу-хост этого генератора, и anyio ПОВТОРНО доставляет
        # CancelledError до фактического завершения задачи. Голый
        # ``await pump_task`` ждёт Task как Future — каждая повторная доставка
        # отменяла бы pump_task ВТОРОЙ раз уже во время зачистки (вторая
        # CancelledError прилетала внутри ``create_subprocess_exec`` в
        # ``kill_process_tree`` и обрывала убийство дерева — opencode
        # переживал отмену, замерено в E2E). ``asyncio.shield`` защищает
        # внутреннюю задачу от повторных отмен: прерывается только наш внешний
        # ``await``, что здесь безопасно проглатывается.
        if not pump_task.done():
            pump_task.cancel()
        try:
            await asyncio.shield(pump_task)
        except (asyncio.CancelledError, Exception):
            pass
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
