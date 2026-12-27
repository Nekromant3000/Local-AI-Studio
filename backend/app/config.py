"""Application paths and persisted defaults."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from .utils import atomic_write_json

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
BASE_DIR = Path(__file__).resolve().parent.parent

DEFAULT_CHAT_DIR = Path(
    os.getenv(
        "GAS_CHAT_DIR",
        str(Path.home() / "Documents" / "Google AI Studio"),
    )
).expanduser()

DATA_DIR = Path(os.getenv("LOCAL_AI_STUDIO_DATA", str(BASE_DIR / "data"))).expanduser()
DATA_DIR = DATA_DIR.resolve()

UPLOAD_DIR = DATA_DIR / "uploads"
BACKUP_DIR = DATA_DIR / "backups"
TRASH_DIR = DATA_DIR / "trash"
THUMB_DIR = DATA_DIR / "thumbnails"
ATTACHMENTS_DIR = DATA_DIR / "attachments"
URL_CACHE_DIR = DATA_DIR / "url_cache"
CHAT_META_DIR = DATA_DIR / "chat_meta"
YOUTUBE_CACHE_DIR = DATA_DIR / "youtube_cache"
# Шаг 8.1: привязки чатов к рабочим папкам ПК (Python выполняет код прямо в них).
WORKSPACE_META_DIR = DATA_DIR / "workspaces"
# Удалённые воркспейсы: папки, загруженные с телефона / ноутбука через
# POST /api/fs/upload-workspace. Каждая загрузка — изолированная директория
# remote_workspaces/<timestamp>_<safe_name>/, привязанная к своему чату.
REMOTE_WORKSPACES_DIR = DATA_DIR / "remote_workspaces"
SETTINGS_FILE = DATA_DIR / "settings.json"
FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"


def _stored_chat_dir() -> str | None:
    """Активная папка чатов из settings.json (выбор через UI), если задана."""
    try:
        if SETTINGS_FILE.is_file():
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                stored = str(raw.get("chatDir") or "").strip()
                if stored:
                    return stored
    except (OSError, json.JSONDecodeError):
        return None
    return None


# Приоритет: выбор пользователя (settings.json) → GAS_CHAT_DIR → Documents\Google AI Studio.
CHAT_DIR = Path(_stored_chat_dir() or DEFAULT_CHAT_DIR).expanduser().resolve()

# Уровни мышления (Thinking Level) — наш внутренний канон.
THINKING_LEVELS = ("NONE", "LOW", "MEDIUM", "HIGH", "EXTRA_HIGH")
DEFAULT_THINKING_LEVEL = "HIGH"
THINKING_MAX_OUTPUT_TOKENS = 65536

# Отображение в аргумент reasoning_effort OpenAI-совместимых API.
REASONING_EFFORT_BY_LEVEL: dict[str, str] = {
    "NONE": "none",
    "LOW": "low",
    "MEDIUM": "medium",
    "HIGH": "high",
    "EXTRA_HIGH": "high",
}

# Запись в GAS-поле runSettings.thinkingLevel (обратная совместимость с GAS).
GAS_THINKING_BY_LEVEL: dict[str, str] = {
    "NONE": "THINKING_NONE",
    "LOW": "THINKING_LOW",
    "MEDIUM": "THINKING_HIGH",
    "HIGH": "THINKING_HIGH",
    "EXTRA_HIGH": "THINKING_HIGH",
}

# Чтение устаревших GAS-значений.
GAS_LEVEL_ALIASES: dict[str, str] = {
    "THINKING_NONE": "NONE",
    "THINKING_MINIMAL": "LOW",
    "THINKING_LOW": "LOW",
    "THINKING_HIGH": "HIGH",
}


def normalize_thinking_level(value: Any, fallback: str = DEFAULT_THINKING_LEVEL) -> str:
    """Приводит значение уровня мышления к канону THINKING_LEVELS."""
    text = str(value or "").strip().upper()
    if text in THINKING_LEVELS:
        return text
    if text in GAS_LEVEL_ALIASES:
        return GAS_LEVEL_ALIASES[text]
    return fallback


# Провайдеры веб-поиска (Шаг 5.1). По умолчанию — локальный стек
# «SearXNG + Crawl4AI»: SearXNG в Docker (docker-compose.yml в корне),
# Crawl4AI — локальный PyPI-сервер crawl4ai_server.py (.crawl4ai_venv);
# клиент — backend/app/services/searxng_crawl.py. Приватный метасearch +
# обход страниц с cookies, без внешних ключей.
# ddgs и остальные — запасные (при отказе стека поиск уходит в резервную цепочку).
SEARCH_PROVIDERS = ("searxng_crawl", "ddgs", "searxng", "brave", "tavily")
DEFAULT_SEARCH_PROVIDER = "searxng_crawl"
SEARCH_MODES = ("auto", "always", "deep")
DEFAULT_SEARCH_MODE = "auto"

# «Вайб-шопинг» (Этапы 1–2): режим подбора товаров и фильтр площадок.
# Выкл — витрина полностью отключена (товарный поиск не запускается даже при
# включённом Веб-поиске); Авто — карточки товаров только в shopping-запросах
# («купи», «сколько стоит»); Включён — подбор к каждому веб-поиску.
# Город/ПВЗ — для доставки и видимого браузера (POST /api/search/open-browser-profile).
SHOP_MODES = ("off", "auto", "on")
DEFAULT_SHOP_MODE = "auto"
SHOP_SCOPES = ("retail", "marketplaces", "all")
DEFAULT_SHOP_SCOPE = "all"
DEFAULT_SHOP_CITY = "Тольятти"

# CLI-агент (Харнес): внешний командный агент (opencode / claude / gemini /
# custom), запускаемый в рабочей папке чата. Настройки видны и редактируются
# ТОЛЬКО локальным ПК или доверенным устройством (is_local or is_trusted).
HARNESS_PRESETS = ("opencode", "claude", "gemini", "custom")
DEFAULT_HARNESS_PRESET = "opencode"
# Флаги opencode (проверено по `opencode run --help`):
# * --standalone — приватный сервер вместо фонового сервиса: генерация идёт в
#   прямых дочерних процессах обёртки, которые надёжно убиваются taskkill /F /T
#   (фоновый opencode.exe переживал смерть обёртки и жёг токены в LM Studio);
# * --thinking — стримит блоки размышлений в stdout в реальном времени, чтобы
#   watchdog харнеса не срабатывал во время долгого рассуждения локальной модели.
HARNESS_PRESET_COMMANDS: dict[str, str] = {
    "opencode": 'opencode run --standalone --thinking "{prompt}"',
    "claude": 'claude -p "{prompt}"',
    "gemini": 'gemini -p "{prompt}"',
}
DEFAULT_HARNESS_CUSTOM_CMD = 'opencode run --standalone --thinking "{prompt}"'

# Deep Research: адаптивная многораундовая проверка фактов (аналог Perplexity).
# Раунд 1 — широкие запросы (до SEARCH_DEEP_ROUND1_QUERIES); раунд 2 — уточнения
# по найденному (всегда); раунд 3 — только при противоречиях/пробелах в фактах.
SEARCH_DEEP_ROUNDS = 3
SEARCH_DEEP_ROUND1_QUERIES = 3
# Раунды 2+ собирают короткие выдержки (1-2 предложения), вписываясь в бюджет.
SEARCH_DEEP_SHORT_SNIPPET_TOKENS = 150
# Суммарный бюджет выдержек в финальном промпте: ~6-7k токенов для русского текста.
SEARCH_DEEP_BUDGET_TOKENS = 6500

DEFAULT_SETTINGS: dict[str, Any] = {
    "baseUrl": "http://localhost:1234/v1",
    "apiKey": "",
    "model": "",
    "reasoningMode": False,
    "thinkingLevel": DEFAULT_THINKING_LEVEL,
    "temperature": 1.0,
    "maxOutputTokens": 8192,
    "topP": 0.95,
    "sendAttachments": True,
    "contextWindow": 131072,
    "urlContext": True,
    "searchProvider": DEFAULT_SEARCH_PROVIDER,
    "searxngUrl": "",
    "braveApiKey": "",
    "tavilyApiKey": "",
    "searchEnabled": False,
    "searchMode": DEFAULT_SEARCH_MODE,
    # «Вайб-шопинг»: режим (auto/on), фильтр площадок (retail/marketplaces/all)
    # и город/ПВЗ по умолчанию (RightPanel → глобальные настройки).
    "vibeShoppingMode": DEFAULT_SHOP_MODE,
    "shopScope": DEFAULT_SHOP_SCOPE,
    "shopCity": DEFAULT_SHOP_CITY,
    "responseVerbosity": "concise",
    # «Чистый русский» (по умолчанию включён): системная директива против
    # CJK-иероглифов и случайных англицизмов в русских ответах (llm.py).
    "cleanRussian": True,
    # «Режим Диагноста» (по умолчанию выключен): системная директива — при
    # описании проблемы/ошибки без ключевых вводных модель сначала задаёт
    # диагностические вопросы (llm.py). При включённом Веб-поиске диагностика
    # и так входит в выдержки поиска (search_service.py).
    "diagnosticMode": False,
    "chatDir": str(DEFAULT_CHAT_DIR),
    # Сетевой доступ (Tailscale / LAN): хост биндинга и PIN для внешних клиентов.
    "networkAccessEnabled": True,
    "networkPin": "",
    # Доверенные устройства: id из localStorage клиента (X-Device-Id). Только
    # локальный ПК или доверенное устройство может менять networkPin.
    "trustedDeviceIds": [],
    # Версия сессии: при смене/сбросе PIN увеличивается, и все старые cookie
    # las_session (подписанные HMAC от прежней версии) мгновенно недействительны.
    "pinEpoch": 1,
    # Журнал устройств, входивших по PIN: {deviceId, ip, userAgent, name,
    # lastLogin, trusted, isLocal}. Обновляется при каждом /api/auth/verify.
    "devices": [],
    # CLI-агент (Харнес): пресет команды, кастомная команда и тумблер
    # «открывать окно терминала на ПК». Просмотр/изменение — только через
    # /api/settings/harness (строго is_local or is_trusted); в общий
    # public_settings эти ключи не попадают.
    "harnessPreset": DEFAULT_HARNESS_PRESET,
    "harnessCustomCmd": DEFAULT_HARNESS_CUSTOM_CMD,
    "harnessShowTerminal": False,
}

DEFAULT_CHAT_RUN_SETTINGS: dict[str, Any] = {
    "temperature": 1.0,
    "model": "models/gemini-3.7-flash",
    "topP": 0.95,
    "topK": 64,
    "maxOutputTokens": 8192,
    "thinkingLevel": "THINKING_HIGH",
    "enableCodeExecution": False,
    "enableSearchAsATool": False,
    "enableBrowseAsATool": False,
    "enableImageSearch": False,
    "enableGoogleMaps": False,
}


def ensure_dirs() -> None:
    for path in (
        DATA_DIR,
        UPLOAD_DIR,
        BACKUP_DIR,
        TRASH_DIR,
        THUMB_DIR,
        ATTACHMENTS_DIR,
        URL_CACHE_DIR,
        CHAT_META_DIR,
        YOUTUBE_CACHE_DIR,
        WORKSPACE_META_DIR,
        REMOTE_WORKSPACES_DIR,
    ):
        path.mkdir(parents=True, exist_ok=True)


def load_settings() -> dict[str, Any]:
    ensure_dirs()
    stored: dict[str, Any] = {}
    if SETTINGS_FILE.is_file():
        try:
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                stored = raw
        except (OSError, json.JSONDecodeError):
            stored = {}

    settings = copy.deepcopy(DEFAULT_SETTINGS)
    for key, value in stored.items():
        if key in settings:
            settings[key] = value
    if "thinkingLevel" not in stored and "reasoningMode" in stored:
        settings["thinkingLevel"] = "HIGH" if stored.get("reasoningMode") else "NONE"
    settings["thinkingLevel"] = normalize_thinking_level(settings.get("thinkingLevel"))
    provider = str(settings.get("searchProvider") or "").strip().lower()
    settings["searchProvider"] = (
        provider if provider in SEARCH_PROVIDERS else DEFAULT_SEARCH_PROVIDER
    )
    mode = str(settings.get("searchMode") or "").strip().lower()
    settings["searchMode"] = mode if mode in SEARCH_MODES else DEFAULT_SEARCH_MODE
    # «Вайб-шопинг»: режим/фильтр площадок — из whitelist, город — непустая строка.
    shop_mode = str(settings.get("vibeShoppingMode") or "").strip().lower()
    settings["vibeShoppingMode"] = (
        shop_mode if shop_mode in SHOP_MODES else DEFAULT_SHOP_MODE
    )
    shop_scope = str(settings.get("shopScope") or "").strip().lower()
    settings["shopScope"] = (
        shop_scope if shop_scope in SHOP_SCOPES else DEFAULT_SHOP_SCOPE
    )
    shop_city = str(settings.get("shopCity") or "").strip()
    settings["shopCity"] = shop_city or DEFAULT_SHOP_CITY
    # CLI-агент (Харнес): валидация пресета и дефолты кастомной команды.
    preset = str(settings.get("harnessPreset") or "").strip().lower()
    settings["harnessPreset"] = (
        preset if preset in HARNESS_PRESETS else DEFAULT_HARNESS_PRESET
    )
    custom_cmd = str(settings.get("harnessCustomCmd") or "").strip()
    settings["harnessCustomCmd"] = custom_cmd or DEFAULT_HARNESS_CUSTOM_CMD
    settings["harnessShowTerminal"] = bool(settings.get("harnessShowTerminal", False))
    return settings


def save_settings(settings: dict[str, Any]) -> dict[str, Any]:
    ensure_dirs()
    current = load_settings()
    for key in DEFAULT_SETTINGS:
        if key in settings:
            current[key] = settings[key]
    atomic_write_json(SETTINGS_FILE, current)
    return current


def public_settings(settings: dict[str, Any]) -> dict[str, Any]:
    result = {key: settings.get(key, DEFAULT_SETTINGS[key]) for key in DEFAULT_SETTINGS}
    result["apiKey"] = ""
    result["hasApiKey"] = bool(settings.get("apiKey"))
    # Ключи веб-поиска наружу не отдаём — только признак «ключ сохранён».
    for key, flag in (("braveApiKey", "hasBraveApiKey"), ("tavilyApiKey", "hasTavilyApiKey")):
        result[key] = ""
        result[flag] = bool(settings.get(key))
    # PIN сетевого доступа наружу не отдаём — только признак «PIN задан».
    result["networkPin"] = ""
    result["hasNetworkPin"] = bool(str(settings.get("networkPin") or "").strip())
    # Настройки CLI-агента (Харнес) в общий /api/settings не отдаём: их
    # просмотр и изменение доступны строго через /api/settings/harness
    # (только локальный ПК или доверенное устройство).
    for key in ("harnessPreset", "harnessCustomCmd", "harnessShowTerminal"):
        result.pop(key, None)
    return result


def chat_local_defaults(settings: dict[str, Any]) -> dict[str, Any]:
    thinking_level = normalize_thinking_level(settings.get("thinkingLevel"))
    return {
        "baseUrl": settings.get("baseUrl", DEFAULT_SETTINGS["baseUrl"]),
        "model": settings.get("model", ""),
        "reasoningMode": thinking_level != "NONE",
        "thinkingLevel": thinking_level,
        "temperature": settings.get("temperature", 1.0),
        "maxOutputTokens": settings.get("maxOutputTokens", 8192),
        "topP": settings.get("topP", 0.95),
        "sendAttachments": bool(settings.get("sendAttachments", True)),
        "contextWindow": settings.get("contextWindow", 131072),
        "urlContext": bool(settings.get("urlContext", True)),
        "searchEnabled": bool(settings.get("searchEnabled", False)),
        "searchMode": (
            settings.get("searchMode")
            if settings.get("searchMode") in SEARCH_MODES
            else DEFAULT_SEARCH_MODE
        ),
    }


class ChatDirError(ValueError):
    """Ошибка смены активной папки чатов."""


def _rebind_chat_dir(new_dir: Path) -> None:
    """Модули пакета делают ``from .config import CHAT_DIR`` и держат копию
    ссылки; обновляем их модульные глобалы, чтобы смена папки действовала
    сразу, без перезапуска сервера."""
    import sys

    package = __package__ or "app"
    for name, module in list(sys.modules.items()):
        if module is None:
            continue
        if name != package and not name.startswith(package + "."):
            continue
        if getattr(module, "CHAT_DIR", None) is not None:
            module.CHAT_DIR = new_dir


def set_chat_dir(path: str | Path) -> Path:
    """Меняет активную папку чатов: валидация, ребинг CHAT_DIR во всех
    модулях, сохранение в settings.json, сброс кэшей индексатора."""
    raw_path = str(path or "").strip()
    if not raw_path:
        raise ChatDirError("Папка не выбрана")
    candidate = Path(raw_path).expanduser()
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise ChatDirError(f"Некорректный путь к папке: {exc}") from exc
    if not resolved.is_dir():
        raise ChatDirError(f"Папка не существует: {resolved}")

    global CHAT_DIR
    CHAT_DIR = resolved
    _rebind_chat_dir(resolved)

    settings = load_settings()
    settings["chatDir"] = str(resolved)
    save_settings(settings)

    from .gas_store import invalidate_cache

    invalidate_cache(full=True)
    return resolved
