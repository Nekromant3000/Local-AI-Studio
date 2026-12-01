"""Локальная база памяти чатов (Шаг 6.2): SQLite FTS5 + эмбеддинги и реранкер на CPU.

Хранение намеренно разделено: сырой текст + метаданные живут в таблице ``chunks``,
векторы — отдельными блобами в тех же строках со меткой модели эмбеддингов.
При смене модели эмбеддингов старые векторы просто сбрасываются (текст не теряется —
векторы пересчитываются при следующей индексации).

Индексация инкрементальная по ``mtime`` файла чата; чаты из чёрного списка
(``data/memory_settings.json`` → ``excludedChatIds``) не индексируются вовсе.
Шаг 6.3: чаты-«генераторы промптов» («окно №5», «архитектор промптов», …)
автоматически попадают в чёрный список, если пользователь не настраивал их
вручную (``manualChatIds``).
Нарезка: только чистые смысловые пары «Вопрос пользователя + Финальный ответ
модели»; ``isThought``-чанки, ``<think>``-блоки, HTML-выгрузки поиска и
системные инструкции вырезаются; Markdown-блоки кода никогда не разрываются.

Поиск гибриднный: топ-кандидаты по косинусному сходству + SQLite FTS5 (BM25),
затем кросс-энкодер реранкер (CPU), время-распад по ``chat_mtime`` и статусы
``verified`` (✅ бонус) / ``failed`` (❌ не выдаётся). Порог отсечения — 0.35.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from .config import CHAT_DIR, DATA_DIR, ensure_dirs
from .gas_store import SKIP_EXTENSIONS
from .utils import atomic_write_json, chat_id_decode, chat_id_encode, utc_now_iso

logger = logging.getLogger("local-ai-studio.rag")

MEMORY_DB = DATA_DIR / "memory.db"
MEMORY_SETTINGS_FILE = DATA_DIR / "memory_settings.json"

# Лёгкие CPU-модели (без нагрузки на VRAM): multilingual MiniLM — компактный
# мультиязычный эмбедер; реранкер подбирается из списка (первый удачный).
# (fastembed 0.7.4: TextCrossEncoder живёт в fastembed.rerank.cross_encoder.)
EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
RERANKER_CANDIDATES = (
    "BAAI/bge-reranker-base",
    "jinaai/jina-reranker-v2-base-multilingual",
    "jinaai/jina-reranker-v1-tiny-en",
)

MAX_CHUNK_CHARS = 1600          # целевой размер чанка (символов)
VECTOR_CANDIDATES = 15          # кандидатов по косинусному сходству
FTS_CANDIDATES = 15             # кандидатов по BM25
RERANK_CANDIDATES = 15          # кандидатов, пропускаемых через реранкер
SCORE_THRESHOLD = 0.35          # порог релевантности финального скора
FRESHNESS_HALF_LIFE_DAYS = 365.0  # время-распад: половина веса за год
FRESHNESS_FLOOR = 0.55          # нижняя граница коэффициента свежести
VERIFIED_BONUS = 1.15           # ✅ рабочее решение
NEUTRAL_BONUS = 1.0
STATUS_VALUES = ("neutral", "verified", "failed")
STATUS_LABELS = {"verified": "✅", "failed": "❌", "neutral": ""}

_THINK_RE = re.compile(r"(?is)<\/?think(?:ing)?\b[^>]*>")
_THINK_BLOCK_RE = re.compile(r"(?is)<think(?:ing)?\b[^>]*>.*?(?:</think(?:ing)?\b>|$)")
# HTML-выгрузки поиска/grounding из экспортов Google AI Studio.
_SEARCH_EXPORT_RE = re.compile(
    r"(?is)<(?:webpage|web_search|grounding|search_export|html|body)\b[^>]*>.*?(?:</(?:webpage|web_search|grounding|search_export|html|body)>|$)"
)
_HTML_TAG_RE = re.compile(r"(?i)</?(?:p|br|div|span|a|b|i|em|strong|u|code|pre|ul|ol|li|h[1-6]|table|tr|td|th|img|script|style)\b[^>]*/?>")
_FENCE_RE = re.compile(r"(?s)(```.*?```|~~~.*?~~~)")
_FTS_TOKEN_RE = re.compile(r"[\w\d_]{3,}", re.UNICODE)

# Шаг 6.3: чаты-«архитекторы промптов» (мета-окна генерации инструкций)
# загрязняют глобальный поиск шаблонами промптов, поэтому при индексации они
# автоматически уходят в чёрный список — если пользователь сам ничего не
# настраивал для этого чата (``manualChatIds`` в memory_settings.json).
_META_PROMPT_NAME_RE = re.compile(
    r"(?:окно\s*[№#]\s*\d+"
    r"|архитектор\s+промптов"
    r"|генератор\s+промптов"
    r"|конструктор\s+промптов"
    r"|библиотека\s+промптов)",
    re.IGNORECASE,
)


def is_meta_prompt_chat(name: str) -> bool:
    """Название чата указывает на мета-окно генерации промптов/инструкций."""
    return bool(_META_PROMPT_NAME_RE.search(Path(name or "").stem))

_models_lock = threading.Lock()
_embedder: Any = None
_reranker: Any = None
_reranker_name: str = ""
_db_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Настройки чёрного списка (data/memory_settings.json)
# ---------------------------------------------------------------------------

def load_memory_settings() -> dict[str, Any]:
    ensure_dirs()
    settings: dict[str, Any] = {"excludedChatIds": [], "manualChatIds": []}
    if MEMORY_SETTINGS_FILE.is_file():
        try:
            import json

            raw = json.loads(MEMORY_SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                excluded = raw.get("excludedChatIds")
                if isinstance(excluded, list):
                    settings["excludedChatIds"] = [str(x) for x in excluded]
                manual = raw.get("manualChatIds")
                if isinstance(manual, list):
                    settings["manualChatIds"] = [str(x) for x in manual]
        except (OSError, ValueError):
            pass
    return settings


def save_memory_settings(settings: dict[str, Any]) -> None:
    ensure_dirs()
    atomic_write_json(MEMORY_SETTINGS_FILE, settings)


def excluded_chat_ids() -> list[str]:
    return load_memory_settings()["excludedChatIds"]


# ---------------------------------------------------------------------------
# Модельный слой (ленивая загрузка, строго CPU)
# ---------------------------------------------------------------------------

def get_embedder() -> Any:
    global _embedder
    if _embedder is None:
        with _models_lock:
            if _embedder is None:
                from fastembed import TextEmbedding

                logger.info("Loading embedding model %s (CPU)", EMBED_MODEL)
                _embedder = TextEmbedding(
                    model_name=EMBED_MODEL,
                    threads=4,
                    providers=["CPUExecutionProvider"],
                )
    return _embedder


def get_reranker() -> Any:
    """Первый успешно загрузившийся кросс-энкодер из RERANKER_CANDIDATES (CPU)."""
    global _reranker, _reranker_name
    if _reranker is None and _reranker_name != "unavailable":
        with _models_lock:
            if _reranker is None and _reranker_name != "unavailable":
                try:
                    from fastembed.rerank.cross_encoder import TextCrossEncoder
                except ImportError:  # старые версии выносят класс в корень пакета
                    from fastembed import TextCrossEncoder  # type: ignore[attr-defined,no-redef]

                for name in RERANKER_CANDIDATES:
                    try:
                        logger.info("Loading reranker %s (CPU)", name)
                        _reranker = TextCrossEncoder(
                            model_name=name,
                            threads=4,
                            providers=["CPUExecutionProvider"],
                        )
                        _reranker_name = name
                        break
                    except Exception as exc:  # noqa: BLE001 — пробуем следующую модель
                        logger.warning("Reranker %s failed to load: %s", name, exc)
                if _reranker is None:
                    _reranker_name = "unavailable"
    return _reranker


def _rerank_scores(reranker: Any, pairs: list[tuple[str, str]]) -> list[float]:
    """Скоры релевантности 0..1: fastembed 0.7.x — rerank_pairs, 0.4.x — pair_score."""
    score_fn = getattr(reranker, "rerank_pairs", None) or getattr(reranker, "pair_score", None)
    if score_fn is None:
        raise RuntimeError("reranker API not found (rerank_pairs/pair_score)")
    raw = [float(score) for score in score_fn(pairs)]
    if raw and min(raw) >= 0.0 and max(raw) <= 1.0:
        return raw  # модель уже отдаёт вероятности
    return [_sigmoid(value) for value in raw]


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(MEMORY_DB, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chats (
            chat_id TEXT PRIMARY KEY,
            chat_name TEXT NOT NULL,
            chat_title TEXT NOT NULL,
            chat_mtime_ns INTEGER NOT NULL,
            indexed_at TEXT NOT NULL,
            chunk_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            chat_title TEXT NOT NULL,
            chat_mtime_ns INTEGER NOT NULL,
            frame_index INTEGER NOT NULL,
            text TEXT NOT NULL,
            embedding_blob BLOB,
            embedding_model TEXT,
            status TEXT NOT NULL DEFAULT 'neutral',
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_chunks_chat ON chunks(chat_id);
        CREATE INDEX IF NOT EXISTS idx_chunks_frame ON chunks(chat_id, frame_index);
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            text,
            chat_id UNINDEXED,
            chat_title UNINDEXED,
            tokenize='unicode61 remove_diacritics 2'
        );
        """
    )


def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _delete_chat_rows(conn: sqlite3.Connection, chat_id: str) -> None:
    conn.execute("DELETE FROM chunks_fts WHERE chat_id = ?", (chat_id,))
    conn.execute("DELETE FROM chunks WHERE chat_id = ?", (chat_id,))
    conn.execute("DELETE FROM chats WHERE chat_id = ?", (chat_id,))


# ---------------------------------------------------------------------------
# Очистка и нарезка текста
# ---------------------------------------------------------------------------

def clean_text(text: str) -> str:
    """Убирает ``<think>``-блоки, HTML-выгрузки поиска и HTML-теги выгрузки."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub(" ", text)
    cleaned = _THINK_RE.sub(" ", cleaned)
    cleaned = _SEARCH_EXPORT_RE.sub(" ", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def _hard_split(unit: str, max_chars: int) -> list[str]:
    """Разрез длинного текста вне кода — по границам строк/пробелов."""
    pieces: list[str] = []
    while len(unit) > max_chars:
        cut = unit.rfind("\n", 0, max_chars)
        if cut < max_chars // 3:
            cut = unit.rfind(" ", 0, max_chars)
        if cut < max_chars // 3:
            cut = max_chars
        pieces.append(unit[:cut].rstrip())
        unit = unit[cut:].lstrip("\n")
    if unit.strip():
        pieces.append(unit)
    return pieces


def split_preserving_code(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """Нарезка текста на чанки: Markdown-блоки кода (```/~~~) всегда целиком
    внутри одного чанка — разрыв строго между блоками кода и абзацами."""
    text = text.strip()
    if not text:
        return []
    units: list[str] = []
    position = 0
    for match in _FENCE_RE.finditer(text):
        plain = text[position:match.start()]
        for paragraph in re.split(r"\n\s*\n", plain):
            paragraph = paragraph.strip()
            if not paragraph:
                continue
            if len(paragraph) > max_chars:
                units.extend(_hard_split(paragraph, max_chars))
            else:
                units.append(paragraph)
        units.append(match.group(0).strip())  # блок кода — неделимая единица
        position = match.end()
    tail = text[position:].strip()
    for paragraph in re.split(r"\n\s*\n", tail):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) > max_chars:
            units.extend(_hard_split(paragraph, max_chars))
        else:
            units.append(paragraph)

    chunks: list[str] = []
    current = ""
    for unit in units:
        if current and len(current) + len(unit) + 2 > max_chars:
            chunks.append(current)
            current = ""
        if not unit:
            continue
        current = f"{current}\n\n{unit}".strip() if current else unit
    if current:
        chunks.append(current)
    return chunks


def iter_frames(raw: dict[str, Any]) -> Iterable[tuple[int, str, str]]:
    """Смысловые пары «Вопрос пользователя + Финальный ответ модели».

    Пропускаются ``isThought``-чанки (и ``<think>`` внутри текста), HTML-выгрузки
    поиска, вложения и блоки исполняемого кода. ``frame_index`` — порядковый
    номер пользовательского вопроса в чате (0 — ответы без вопроса).
    """
    chunks = raw.get("chunkedPrompt", {}).get("chunks", [])
    frame_index = -1
    question = ""
    answer_parts: list[str] = []

    def flush() -> tuple[int, str, str] | None:
        nonlocal answer_parts
        answer = clean_text("\n\n".join(answer_parts)).strip()
        answer_parts = []
        if not answer:
            return None
        return (max(frame_index, 0), question.strip(), answer)

    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        role = chunk.get("role")
        if chunk.get("isThought") or chunk.get("thought"):
            continue
        if role == "user":
            if frame_index >= 0 or answer_parts:
                pair = flush()
                if pair:
                    yield pair
            frame_index += 1
            question = clean_text(str(chunk.get("text") or ""))
            continue
        if role == "model":
            # HTML-выгрузки поиска (grounding-чанки) в индекс не попадают.
            if "grounding" in chunk or "errorMessage" in chunk:
                continue
            text = clean_text(str(chunk.get("text") or ""))
            if text:
                answer_parts.append(text)
    pair = flush()
    if pair:
        yield pair


# ---------------------------------------------------------------------------
# Индексация
# ---------------------------------------------------------------------------

def _embed_batch(embedder: Any, texts: list[str]) -> list[bytes]:
    blobs: list[bytes] = []
    if not texts:
        return blobs
    embed_fn = getattr(embedder, "embed", None) or embedder.add  # fastembed 0.7.x / 0.4.x
    for vector in embed_fn(texts):
        array = np.asarray(vector, dtype=np.float32)
        norm = float(np.linalg.norm(array))
        if norm > 0:
            array = array / norm
        blobs.append(array.tobytes())
    return blobs


def _reindex_chat(
    conn: sqlite3.Connection,
    embedder: Any,
    model_name: str,
    path: Path,
    name: str,
    chat_id: str,
    mtime_ns: int,
) -> int:
    """Пересобирает чанки одного чата; возвращает число чанков (-1 — файл не читается)."""
    try:
        import json

        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict) or not isinstance(raw.get("chunkedPrompt"), dict):
            return -1
    except (OSError, ValueError):
        return -1

    # Сохраняем метки ✅/❌ между пересборками индекса.
    old_status = {
        int(row["frame_index"]): str(row["status"])
        for row in conn.execute(
            "SELECT frame_index, status FROM chunks WHERE chat_id = ? AND status != 'neutral'",
            (chat_id,),
        )
    }
    _delete_chat_rows(conn, chat_id)

    pairs = list(iter_frames(raw))
    metas: list[tuple[int, str]] = []
    for frame_index, question, answer in pairs:
        header = f"[{name}]\nВопрос: {question[:400]}\n" if question else f"[{name}]\n"
        for part in split_preserving_code(answer):
            metas.append((frame_index, header + part))
    if metas:
        blobs = _embed_batch(embedder, [text for _, text in metas])
        now = utc_now_iso()
        for (frame_index, text), blob in zip(metas, blobs):
            cursor = conn.execute(
                "INSERT INTO chunks(chat_id, chat_title, chat_mtime_ns, frame_index,"
                " text, embedding_blob, embedding_model, status, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    chat_id,
                    name,
                    mtime_ns,
                    frame_index,
                    text,
                    blob,
                    model_name,
                    old_status.get(frame_index, "neutral"),
                    now,
                ),
            )
            chunk_id = cursor.lastrowid
            conn.execute(
                "INSERT INTO chunks_fts(rowid, text, chat_id, chat_title)"
                " VALUES(?,?,?,?)",
                (chunk_id, text, chat_id, name),
            )
    conn.execute(
        "INSERT INTO chats(chat_id, chat_name, chat_title, chat_mtime_ns, indexed_at, chunk_count)"
        " VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET"
        " chat_name = excluded.chat_name, chat_title = excluded.chat_title,"
        " chat_mtime_ns = excluded.chat_mtime_ns, indexed_at = excluded.indexed_at,"
        " chunk_count = excluded.chunk_count",
        (chat_id, name, name, mtime_ns, utc_now_iso(), len(metas)),
    )
    return len(metas)


def index_all_chats() -> dict[str, Any]:
    """Инкрементальная индексация всех чатов активной папки (по mtime файла).

    Шаг 6.3: чаты-генераторы промптов («окно №5», «архитектор промптов», …)
    автоматически добавляются в ``excludedChatIds`` (если чат не настраивался
    пользователем вручную) — шаблоны промптов не должны загрязнять поиск.
    """
    started = time.monotonic()
    settings = load_memory_settings()
    excluded = set(settings["excludedChatIds"])
    manual = set(settings["manualChatIds"])
    auto_excluded: list[str] = []
    embedder = get_embedder()
    model_name = str(getattr(embedder, "model_name", EMBED_MODEL))

    with _db_lock:
        conn = _connect()
        try:
            # Защита от смены модели эмбеддингов: текст храним отдельно —
            # старые векторы сбрасываем, они будут пересчитаны заново.
            previous_model = _get_meta(conn, "embedding_model")
            if previous_model is not None and previous_model != model_name:
                conn.execute("UPDATE chunks SET embedding_blob = NULL, embedding_model = NULL")
                logger.info("Embedding model changed %s -> %s, vectors reset", previous_model, model_name)
            _set_meta(conn, "embedding_model", model_name)

            known_ids = {
                str(row["chat_id"]) for row in conn.execute("SELECT chat_id FROM chats")
            }
            seen_ids: set[str] = set()
            indexed = 0
            updated = 0
            skipped = 0
            removed = 0
            total_chunks = 0
            failed: list[str] = []

            chat_names: list[str] = []
            if CHAT_DIR.is_dir():
                chat_names = sorted(entry.name for entry in CHAT_DIR.iterdir() if entry.is_file())
            for name in chat_names:
                if name.startswith(".") or Path(name).suffix.lower() in SKIP_EXTENSIONS:
                    continue
                path = CHAT_DIR / name
                chat_id = chat_id_encode(name)
                seen_ids.add(chat_id)
                if (
                    chat_id not in excluded
                    and chat_id not in manual
                    and is_meta_prompt_chat(name)
                ):
                    # Авто-защита: мета-окно генерации промптов уходит в чёрный
                    # список, пользователь его не настраивал.
                    excluded.add(chat_id)
                    auto_excluded.append(name)
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if chat_id in excluded:
                    if chat_id in known_ids:
                        _delete_chat_rows(conn, chat_id)
                        removed += 1
                    continue
                existing = conn.execute(
                    "SELECT chat_mtime_ns, chat_name FROM chats WHERE chat_id = ?",
                    (chat_id,),
                ).fetchone()
                if (
                    existing
                    and existing["chat_mtime_ns"] == stat.st_mtime_ns
                    and existing["chat_name"] == name
                ):
                    skipped += 1
                    continue

                chat_chunks = _reindex_chat(
                    conn, embedder, model_name, path, name, chat_id, stat.st_mtime_ns
                )
                if chat_chunks < 0:
                    failed.append(f"{name}: файл чата не читается как JSON chunkedPrompt")
                    continue
                indexed += 1
                total_chunks += chat_chunks

            # Удалённые/переименованные чаты: вычищаем устаревшие строки.
            for stale_id in known_ids - seen_ids - excluded:
                _delete_chat_rows(conn, stale_id)
                removed += 1

            conn.commit()
        finally:
            conn.close()

    if auto_excluded:
        settings["excludedChatIds"] = sorted(excluded)
        save_memory_settings(settings)
        logger.info(
            "Auto-excluded meta-prompt chats from memory: %s", ", ".join(auto_excluded)
        )

    global _meta_cache_value
    _meta_cache_value = None

    return {
        "indexedChats": indexed,
        "skippedChats": skipped,
        "removedChats": removed,
        "indexedChunks": total_chunks,
        "failedChats": failed,
        "autoExcludedChats": auto_excluded,
        "embeddingModel": model_name,
        "tookMs": int((time.monotonic() - started) * 1000),
    }


def index_single_chat(chat_id: str) -> dict[str, Any]:
    """Индексация одного чата (Шаг 6.3: авто-поиск по сжатым чатам).

    Чаты из чёрного списка (включая автоматически исключённые мета-окна
    промптов) не индексируются; при совпадении ``mtime`` файл не перечитывается.
    """
    name = chat_id_decode(chat_id)
    settings = load_memory_settings()
    excluded = set(settings["excludedChatIds"])
    if chat_id not in excluded and chat_id not in set(settings["manualChatIds"]) and is_meta_prompt_chat(name):
        excluded.add(chat_id)
        settings["excludedChatIds"] = sorted(excluded)
        save_memory_settings(settings)
        logger.info("Auto-excluded meta-prompt chat from memory: %s", name)
    if chat_id in excluded:
        with _db_lock:
            conn = _connect()
            try:
                _delete_chat_rows(conn, chat_id)
                conn.commit()
            finally:
                conn.close()
        return {"chatId": chat_id, "indexed": False, "skipped": True, "excluded": True, "chunks": 0}

    path = CHAT_DIR / name
    if not path.is_file():
        raise FileNotFoundError(f"Чат не найден: {name}")
    started = time.monotonic()
    embedder = get_embedder()
    model_name = str(getattr(embedder, "model_name", EMBED_MODEL))

    with _db_lock:
        conn = _connect()
        try:
            previous_model = _get_meta(conn, "embedding_model")
            if previous_model is not None and previous_model != model_name:
                conn.execute("UPDATE chunks SET embedding_blob = NULL, embedding_model = NULL")
            _set_meta(conn, "embedding_model", model_name)

            stat = path.stat()
            existing = conn.execute(
                "SELECT chat_mtime_ns, chat_name, chunk_count FROM chats WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            if (
                existing
                and existing["chat_mtime_ns"] == stat.st_mtime_ns
                and existing["chat_name"] == name
            ):
                return {
                    "chatId": chat_id,
                    "indexed": False,
                    "skipped": True,
                    "excluded": False,
                    "chunks": int(existing["chunk_count"]),
                    "tookMs": int((time.monotonic() - started) * 1000),
                }
            chunks = _reindex_chat(
                conn, embedder, model_name, path, name, chat_id, stat.st_mtime_ns
            )
            if chunks < 0:
                raise ValueError(f"Файл чата не читается как JSON chunkedPrompt: {name}")
            conn.commit()
        finally:
            conn.close()

    global _meta_cache_value
    _meta_cache_value = None
    return {
        "chatId": chat_id,
        "indexed": True,
        "skipped": False,
        "excluded": False,
        "chunks": chunks,
        "tookMs": int((time.monotonic() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# Гибридный поиск
# ---------------------------------------------------------------------------

def _fts_match(query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return ""
    quoted = " OR ".join(f'"{token.replace(chr(34), "")}"' for token in tokens[:16])
    return quoted


def _sigmoid(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, value))))


def _time_decay(chat_mtime_ns: int, now: float) -> float:
    age_days = max(0.0, (now - chat_mtime_ns / 1_000_000_000) / 86_400.0)
    decay = math.exp(-math.log(2.0) * age_days / FRESHNESS_HALF_LIFE_DAYS)
    return max(FRESHNESS_FLOOR, decay)


def hybrid_search(
    queries: list[str],
    chat_id_filter: str | None = None,
    max_frame_index: int | None = None,
    top_k: int = 4,
) -> list[dict[str, Any]]:
    """Векторы + FTS5 → реранкер (CPU) → Time Decay → статусы → порог 0.35."""
    queries = [q.strip() for q in queries if q and q.strip()]
    if not queries:
        return []
    now = time.time()
    with _db_lock:
        conn = _connect()
        try:
            sql = (
                "SELECT chunk_id, chat_id, chat_title, chat_mtime_ns, frame_index,"
                " text, embedding_blob, embedding_model, status"
                " FROM chunks WHERE status != 'failed'"
            )
            params: list[Any] = []
            if chat_id_filter:
                sql += " AND chat_id = ?"
                params.append(chat_id_filter)
            if max_frame_index is not None:
                sql += " AND frame_index <= ?"
                params.append(int(max_frame_index))
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    if not rows:
        return []

    model_name = str(_meta_cache_get("embedding_model") or EMBED_MODEL)
    embedder = get_embedder()

    # --- Кандидаты: косинусное сходство по всем запросам ---
    query_vectors: list[np.ndarray] = []
    query_fn = getattr(embedder, "query_embed", None) or getattr(embedder, "query", None)
    if query_fn is None:
        query_fn = getattr(embedder, "embed", None) or embedder.add
    for query in queries:
        vector = np.asarray(next(iter(query_fn([query]))), dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        if norm > 0:
            vector = vector / norm
        query_vectors.append(vector)

    matrix: list[np.ndarray | None] = []
    for row in rows:
        blob = row["embedding_blob"]
        stored_model = row["embedding_model"]
        if not blob or (stored_model and stored_model != model_name):
            matrix.append(None)
            continue
        vector = np.frombuffer(blob, dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        if norm > 0:
            vector = vector / norm
        matrix.append(vector)

    vector_scores: dict[int, float] = {}
    fts_scores: dict[int, float] = {}
    for index, row in enumerate(rows):
        vector = matrix[index]
        if vector is not None:
            best = max(float(np.dot(qv, vector)) for qv in query_vectors)
            vector_scores[int(row["chunk_id"])] = max(0.0, best)

    # --- Кандидаты: SQLite FTS5 (BM25) ---
    with _db_lock:
        conn = _connect()
        try:
            for query in queries:
                match = _fts_match(query)
                if not match:
                    continue
                sql = (
                    "SELECT rowid, bm25(chunks_fts) AS rank FROM chunks_fts"
                    " WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?"
                )
                params: list[Any] = [match, FTS_CANDIDATES]
                if chat_id_filter:
                    sql += " AND chat_id = ?"
                    params.append(chat_id_filter)
                for row in conn.execute(sql, params).fetchall():
                    # bm25() — отрицательная «лучше» величина; нормализуем в 0..1
                    score = max(0.0, 1.0 - math.exp(float(row["rank"])))
                    chunk_id = int(row["rowid"])
                    fts_scores[chunk_id] = max(fts_scores.get(chunk_id, 0.0), score)
        except sqlite3.OperationalError as exc:
            logger.warning("FTS query failed: %s", exc)
        finally:
            conn.close()

    # --- Мержим топ-15 по гибридному сигналу ---
    candidate_ids = set(vector_scores) | set(fts_scores)
    hybrid = {
        cid: max(vector_scores.get(cid, 0.0), 0.6 * fts_scores.get(cid, 0.0))
        for cid in candidate_ids
    }
    candidates = sorted(hybrid, key=hybrid.get, reverse=True)[:RERANK_CANDIDATES]
    if not candidates:
        return []

    by_id = {int(row["chunk_id"]): row for row in rows}
    candidates = [cid for cid in candidates if cid in by_id]

    # --- Реранкер (TextCrossEncoder, CPU): пары (запрос, чанк) → 0..1 ---
    reranker = get_reranker()
    rerank_scores: dict[int, float] = {}
    if reranker is not None:
        try:
            pairs = [(query, by_id[cid]["text"]) for query in queries for cid in candidates]
            scores = _rerank_scores(reranker, pairs)
            position = 0
            for _query in queries:
                for cid in candidates:
                    rerank_scores[cid] = max(
                        rerank_scores.get(cid, 0.0), _sigmoid(scores[position])
                    )
                    position += 1
        except Exception as exc:  # noqa: BLE001 — без реранкера не критично
            logger.warning("Rerank failed, falling back to hybrid score: %s", exc)
            rerank_scores = {}

    results: list[dict[str, Any]] = []
    for cid in candidates:
        row = by_id[cid]
        status = str(row["status"])
        base = rerank_scores.get(cid) or hybrid.get(cid, 0.0)
        bonus = VERIFIED_BONUS if status == "verified" else NEUTRAL_BONUS
        final = base * _time_decay(int(row["chat_mtime_ns"]), now) * bonus
        if final < SCORE_THRESHOLD:
            continue
        text = str(row["text"])
        results.append(
            {
                "chunkId": cid,
                "chatId": str(row["chat_id"]),
                "chatTitle": str(row["chat_title"]),
                "frameIndex": int(row["frame_index"]),
                "chatMtime": int(row["chat_mtime_ns"]) / 1_000_000_000,
                "status": status,
                "statusLabel": STATUS_LABELS.get(status, ""),
                "score": round(final, 4),
                "rerankScore": round(rerank_scores.get(cid, 0.0), 4),
                "vectorScore": round(vector_scores.get(cid, 0.0), 4),
                "ftsScore": round(fts_scores.get(cid, 0.0), 4),
                "freshness": round(_time_decay(int(row["chat_mtime_ns"]), now), 4),
                "snippet": text[:900],
            }
        )
    results.sort(key=lambda item: item["score"], reverse=True)
    return results[: max(1, int(top_k))]


_meta_cache_value: tuple[float, dict[str, str]] | None = None


def _meta_cache_get(key: str) -> str | None:
    global _meta_cache_value
    now = time.monotonic()
    if _meta_cache_value is None or now - _meta_cache_value[0] > 30.0:
        with _db_lock:
            conn = _connect()
            try:
                values = {
                    str(row["key"]): str(row["value"])
                    for row in conn.execute("SELECT key, value FROM meta")
                }
            finally:
                conn.close()
        _meta_cache_value = (now, values)
    return _meta_cache_value[1].get(key)


# ---------------------------------------------------------------------------
# Статусы / чёрный список / статус базы
# ---------------------------------------------------------------------------

def get_status() -> dict[str, Any]:
    with _db_lock:
        conn = _connect()
        try:
            chats = conn.execute("SELECT COUNT(*) AS c FROM chats").fetchone()["c"]
            chunks = conn.execute("SELECT COUNT(*) AS c FROM chunks").fetchone()["c"]
            vectors = conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE embedding_blob IS NOT NULL"
            ).fetchone()["c"]
            verified = conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE status = 'verified'"
            ).fetchone()["c"]
            failed = conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE status = 'failed'"
            ).fetchone()["c"]
            model = _get_meta(conn, "embedding_model") or ""
        finally:
            conn.close()
    reranker_model = _reranker_name if _reranker_name not in ("", "unavailable") else (
        "не загружен" if _reranker is None else _reranker_name
    )
    return {
        "indexedChats": int(chats),
        "totalChunks": int(chunks),
        "embeddedChunks": int(vectors),
        "verifiedChunks": int(verified),
        "failedChunks": int(failed),
        "excludedChatIds": excluded_chat_ids(),
        "embeddingModel": model or EMBED_MODEL,
        "rerankerModel": reranker_model,
        "dbPath": str(MEMORY_DB),
    }


def set_excluded(chat_id: str, excluded: bool) -> dict[str, Any]:
    chat_id_decode(chat_id)  # валидация формата id
    settings = load_memory_settings()
    ids = [x for x in settings["excludedChatIds"] if x != chat_id]
    if excluded:
        ids.append(chat_id)
    settings["excludedChatIds"] = ids
    # Ручная настройка чата отключает для него авто-исключение мета-окон (Шаг 6.3).
    manual = [x for x in settings["manualChatIds"] if x != chat_id]
    manual.append(chat_id)
    settings["manualChatIds"] = manual
    save_memory_settings(settings)
    if excluded:
        with _db_lock:
            conn = _connect()
            try:
                _delete_chat_rows(conn, chat_id)
                conn.commit()
            finally:
                conn.close()
    return {"ok": True, "chatId": chat_id, "excluded": bool(excluded), "excludedChatIds": ids}


def mark(chat_id: str, frame_index: int, status: str) -> dict[str, Any]:
    chat_id_decode(chat_id)
    status = str(status or "").strip().lower()
    if status not in STATUS_VALUES:
        raise ValueError(f"Недопустимый статус: {status!r}")
    with _db_lock:
        conn = _connect()
        try:
            cursor = conn.execute(
                "UPDATE chunks SET status = ?, updated_at = ? WHERE chat_id = ? AND frame_index = ?",
                (status, utc_now_iso(), chat_id, int(frame_index)),
            )
            conn.commit()
            updated = cursor.rowcount
        finally:
            conn.close()
    if updated == 0:
        raise LookupError(f"Чат {chat_id}, фрейм {frame_index}: чанки не найдены (нужна индексация)")
    return {
        "ok": True,
        "chatId": chat_id,
        "frameIndex": int(frame_index),
        "status": status,
        "statusLabel": STATUS_LABELS[status],
        "updatedChunks": updated,
    }
