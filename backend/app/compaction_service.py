"""Сервис сжатия истории чатов (Шаг 6.1А-1).

Данные сжатия хранятся отдельно от чатов GAS: ``backend/data/compaction/{chat_id}.json``.
Оригинальные JSON-файлы чатов в ``%USERPROFILE%\\Documents\\Google AI Studio``
НИКОГДА не изменяются — они только читаются.

Структура записи сжатия:
  * ``summary`` — краткий пересказ сжатой середины диалога;
  * ``agreements`` — несгораемый список конкретных договорённостей, цифр,
    флагов и правил;
  * ``styleAndRules`` — несгораемый блок точных формулировок требований/ГОСТов
    и особенностей авторского стиля пользователя (если в чате были вложения
    или образцы текстов);
  * ``pinnedIndices`` — индексы чанков, закреплённые пользователем вручную
    (они НИКОГДА не сжимаются);
  * ``compactedUntilIndex`` — индекс последнего чанка, включённого в сжатие;
  * ``originalTokens`` / ``compactedTokens`` — токенов было / стало.

Схема контекста: [Якорь: первые 2 сообщения] [Середина → summary]
[Горячий хвост: последние 8 сообщений]. Закреплённые сообщения никогда
не попадают в середину.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .attachments import ATTACHMENT_SLOTS, IMAGE_SLOTS
from .config import DATA_DIR, load_settings
from .gas_store import load_raw, resolve_path
from .llm import stream_completion
from .tokens import count_tokens
from .utils import atomic_write_json, chat_id_decode, utc_now_iso

COMPACT_DIR = DATA_DIR / "compaction"

# Жёсткий бюджет одного запроса сжимателя: системный промпт + предыдущий
# summary/agreements/style + порция середины. Гарантированно влезает в окно
# даже малых моделей (131k) и исключает 400 «prompt leaves no room».
MAX_COMPACT_PROMPT_TOKENS = 45_000
# Запас на служебные переводы строк шаблона промпта.
_PROMPT_SAFETY_MARGIN = 256

# Якорь начала и горячий хвост — сообщения, которые никогда не сжимаются.
ANCHOR_MESSAGES = 2
HOT_TAIL_MESSAGES = 8

# chat_id — base64url без паддинга; дополнительно страхуемся от path traversal.
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")

# Сырые base64-изображения в тексте: data-URI целиком и длинные blob'ы.
_DATA_URI_RE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+")
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/]{512,}={0,2}")

DOCUMENT_SLOTS = ("driveDocument", "inlineFile")


class CompactionError(ValueError):
    """Ошибка сервиса сжатия; status_code уходит в HTTP-ответ."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def record_path(chat_id: str) -> Path:
    """Путь к файлу сжатия. chat_id валидируется decoding'ом и маской."""
    chat_id_decode(chat_id)  # InvalidNameError при мусорном id
    if not _SAFE_ID_RE.match(chat_id or ""):
        raise ValueError("Некорректный id чата")
    path = (COMPACT_DIR / f"{chat_id}.json").resolve()
    if COMPACT_DIR.resolve() not in path.parents:
        raise ValueError("Некорректный id чата")
    return path


def empty_record() -> dict[str, Any]:
    return {
        "summary": "",
        "agreements": [],
        "styleAndRules": "",
        "pinnedIndices": [],
        "compactedUntilIndex": 0,
        "originalTokens": 0,
        "compactedTokens": 0,
        "updatedAt": None,
    }


def _normalize_record(raw: dict[str, Any]) -> dict[str, Any]:
    record = empty_record()
    record["summary"] = str(raw.get("summary") or "")
    agreements = raw.get("agreements")
    record["agreements"] = [
        str(item).strip() for item in (agreements if isinstance(agreements, list) else [])
        if str(item).strip()
    ]
    record["styleAndRules"] = str(raw.get("styleAndRules") or "")
    pinned = raw.get("pinnedIndices")
    normalized: list[int] = []
    for item in pinned if isinstance(pinned, list) else []:
        try:
            index = int(item)
        except (TypeError, ValueError):
            continue
        if index >= 0:
            normalized.append(index)
    record["pinnedIndices"] = sorted(set(normalized))
    for key in ("compactedUntilIndex", "originalTokens", "compactedTokens"):
        try:
            record[key] = max(0, int(raw.get(key) or 0))
        except (TypeError, ValueError):
            record[key] = 0
    record["updatedAt"] = raw.get("updatedAt")
    return record


def get_compaction(chat_id: str) -> dict[str, Any]:
    """Текущая запись сжатия (пустой шаблон, если сжатия ещё нет).

    Бросает ``ChatNotFoundError``, если чата нет в папке GAS.
    """
    resolve_path(chat_id)  # только чтение, оригинал не трогаем
    path = record_path(chat_id)
    record = empty_record()
    record["exists"] = False
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        if isinstance(raw, dict):
            stored = _normalize_record(raw)
            stored.pop("exists", None)
            record.update(stored)
            record["exists"] = True
    return record


def _load_record_or_empty(chat_id: str) -> dict[str, Any]:
    path = record_path(chat_id)
    if not path.is_file():
        return empty_record()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return empty_record()
    return _normalize_record(raw) if isinstance(raw, dict) else empty_record()


def save_compaction(chat_id: str, record: dict[str, Any]) -> dict[str, Any]:
    record = _normalize_record(record)
    record["updatedAt"] = utc_now_iso()
    COMPACT_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(record_path(chat_id), record)
    return record


def update_compaction(
    chat_id: str,
    summary: str | None = None,
    agreements: list[str] | None = None,
    style_and_rules: str | None = None,
) -> dict[str, Any]:
    """Ручное редактирование полей выжимки (Шаг 6.1Б).

    Обновляются только переданные поля (``None`` — не трогать); закреплённые
    сообщения, граница ``compactedUntilIndex`` и счётчики сохраняются.
    ``compactedTokens`` пересчитывается по новому содержимому.
    """
    resolve_path(chat_id)
    record = _load_record_or_empty(chat_id)
    if summary is not None:
        record["summary"] = str(summary)
    if agreements is not None:
        record["agreements"] = [
            str(item).strip()
            for item in (agreements if isinstance(agreements, list) else [])
            if str(item).strip()
        ]
    if style_and_rules is not None:
        record["styleAndRules"] = str(style_and_rules)
    record["compactedTokens"] = (
        count_tokens(record["summary"])
        + sum(count_tokens(item) for item in record["agreements"])
        + count_tokens(record["styleAndRules"])
    )
    return save_compaction(chat_id, record)


def delete_compaction(chat_id: str) -> bool:
    """Удаляет запись сжатия. Оригинальный чат не затрагивается."""
    resolve_path(chat_id)
    path = record_path(chat_id)
    if not path.is_file():
        return False
    try:
        path.unlink()
    except OSError as exc:
        raise CompactionError(f"Не удалось удалить запись сжатия: {exc}", 500) from exc
    return True


def toggle_pin_message(chat_id: str, index: int) -> dict[str, Any]:
    """Добавляет/убирает индекс чанка в ``pinnedIndices``."""
    resolve_path(chat_id)
    try:
        index = int(index)
    except (TypeError, ValueError) as exc:
        raise CompactionError("Индекс сообщения должен быть целым числом") from exc
    if index < 0:
        raise CompactionError("Индекс сообщения не может быть отрицательным")
    raw = load_raw(chat_id)
    chunks = raw.get("chunkedPrompt", {}).get("chunks", [])
    if index >= len(chunks):
        raise CompactionError(f"Сообщение {index} не найдено в чате")
    record = _load_record_or_empty(chat_id)
    pinned = set(record["pinnedIndices"])
    pinned ^= {index}
    record["pinnedIndices"] = sorted(pinned)
    return save_compaction(chat_id, record)


# ---------------------------------------------------------------------------
# Разбор чата и границы сегментов
# ---------------------------------------------------------------------------

def _chunk_is_thought(chunk: dict[str, Any]) -> bool:
    if chunk.get("isThought"):
        return True
    parts = chunk.get("parts")
    if isinstance(parts, list) and parts:
        return all(isinstance(part, dict) and part.get("thought") for part in parts)
    return False


def _chunk_has_content(chunk: dict[str, Any]) -> bool:
    if str(chunk.get("text") or "").strip():
        return True
    return any(slot in chunk for slot in ATTACHMENT_SLOTS)


def _iter_real_messages(chunks: list[Any]):
    """(индекс чанка, чанк) для реальных сообщений user/model без мыслей."""
    for index, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            continue
        if chunk.get("role") not in ("user", "model"):
            continue
        if _chunk_is_thought(chunk):
            continue
        if not _chunk_has_content(chunk):
            continue
        yield index, chunk


def _chat_attachments(raw: dict[str, Any]) -> list[str]:
    """Имена документов/файлов, прикреплённых к чату (для styleAndRules)."""
    names: list[str] = []
    for chunk in raw.get("chunkedPrompt", {}).get("chunks", []):
        if not isinstance(chunk, dict):
            continue
        for slot in DOCUMENT_SLOTS:
            payload = chunk.get(slot)
            if isinstance(payload, dict):
                name = str(payload.get("displayName") or payload.get("name") or "").strip()
                names.append(name or ("документ" if slot == "driveDocument" else "файл"))
    return names


# ---------------------------------------------------------------------------
# Один запрос к локальному LLM
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = (
    "Ты — строгий сервис сжатия диалогов. Отвечай ПРОСТЫМ ТЕКСТОМ: без JSON, "
    "без markdown-ограждений (в том числе без ```), без пояснений и преамбул. "
    "Ответ — ровно три секции, каждая начинается с маркера на отдельной строке:"
    "\n===SUMMARY===\n(краткий пересказ всей сжатой середины диалога)"
    "\n===AGREEMENTS===\n- пункт 1\n- пункт 2"
    "\n===STYLE===\n(извлечённые требования/ГОСТы и особенности стиля или пусто)"
    "\nНе выдумывай факты: используй только то, что явно сказано в диалоге."
)


def _strip_image_payloads(text: str) -> str:
    """Убирает из текста сырые base64-изображения (data-URI и длинные blob'ы).

    Описание картинки уже есть в ответах модели, поэтому в запросе сжатия
    достаточно короткой пометки — это экономит сотни тысяч токенов.
    """
    if not text:
        return ""
    text = _DATA_URI_RE.sub("[Изображение]", text)
    return _BASE64_BLOB_RE.sub("[Изображение]", text)


def _message_body(chunk: dict[str, Any]) -> str:
    text = _strip_image_payloads(str(chunk.get("text") or "").strip())
    if text:
        return text
    if any(slot in chunk for slot in IMAGE_SLOTS):
        return "[Изображение]"
    return "(текст сообщения пуст, есть вложение)"


def _render_middle_message(
    index: int, chunk: dict[str, Any], body: str | None = None
) -> str:
    """Строка сообщения для промпта сжимателя (картинки — только пометкой)."""
    role = str(chunk.get("role") or "user")
    marks = [
        "[Изображение]" if slot in IMAGE_SLOTS else slot
        for slot in ATTACHMENT_SLOTS
        if slot in chunk
    ]
    suffix = f" [вложения: {', '.join(marks)}]" if marks else ""
    body = _message_body(chunk) if body is None else body
    return f"[#{index} {role}]{suffix}\n{body}"


def _truncate_to_tokens(text: str, limit: int) -> str:
    """Сжимает текст до лимита токенов (для гигантских одиночных сообщений)."""
    if limit <= 0 or not text:
        return ""
    tokens = count_tokens(text)
    if tokens <= limit:
        return text
    cut = text[: max(1, int(len(text) * limit / max(tokens, 1)))]
    while count_tokens(cut) > limit and len(cut) > 1:
        cut = cut[: max(1, int(len(cut) * 0.9))]
    return cut.rstrip() + " …"


def _next_batch(
    record: dict[str, Any],
    pending: list[tuple[int, dict[str, Any]]],
    attachments: list[str],
) -> list[tuple[int, dict[str, Any]]]:
    """Откусывает от ``pending`` очередную порцию под бюджет промпта.

    Бюджет считается по ТЕКУЩЕМУ record (summary/agreements/style уже
    накопленные), поэтому каждый реальный запрос сжимателя гарантированно
    не превышает ``MAX_COMPACT_PROMPT_TOKENS``.
    """
    overhead = count_tokens(_SYSTEM_PROMPT) + count_tokens(
        _build_llm_prompt(record, [], attachments)
    )
    budget = max(0, MAX_COMPACT_PROMPT_TOKENS - overhead - _PROMPT_SAFETY_MARGIN)
    batch: list[tuple[int, dict[str, Any]]] = []
    used = 0
    while pending:
        index, chunk = pending[0]
        line_tokens = count_tokens(_render_middle_message(index, chunk))
        if batch:
            line_tokens += 2  # разделитель "\n\n" между сообщениями
            if used + line_tokens > budget:
                break
        elif line_tokens > budget:
            # Одиночное сообщение больше всего бюджета: обрезаем его текст.
            pending.pop(0)
            header_tokens = count_tokens(_render_middle_message(index, chunk, body=""))
            room = max(0, budget - header_tokens - 8)
            truncated = _truncate_to_tokens(_message_body(chunk), room)
            batch.append(
                (index, {"role": str(chunk.get("role") or "user"), "text": truncated})
            )
            break
        batch.append(pending.pop(0))
        used += line_tokens
    return batch


def _build_llm_prompt(
    record: dict[str, Any],
    middle: list[tuple[int, dict[str, Any]]],
    attachments: list[str],
) -> str:
    dialogue = "\n\n".join(
        _render_middle_message(index, chunk) for index, chunk in middle
    )
    has_documents = bool(attachments)
    style_task = (
        "В чате есть прикреплённые документы/образцы текстов. Извлеки из диалога "
        "и документов точные формулировки требований, ссылок на ГОСТы/стандарты "
        "и особенности авторского стиля пользователя (термины, тон, форматирование)."
        if has_documents
        else "Если в диалоге явно формулируются требования, ГОСТы или особенности "
        "авторского стиля — извлеки их; иначе верни пустую строку."
    )
    return (
        "PREVIOUS SUMMARY (может быть пустым):\n"
        f"{record['summary'] or '(нет)'}\n\n"
        "EXISTING AGREEMENTS (несгораемые, не теряй их):\n"
        f"{json.dumps(record['agreements'], ensure_ascii=False) or '[]'}\n\n"
        "EXISTING STYLE/RULES BLOCK (несгораемый, не затирай):\n"
        f"{record['styleAndRules'] or '(нет)'}\n\n"
        f"ATTACHMENTS IN CHAT: {json.dumps(attachments, ensure_ascii=False)}\n"
        f"{style_task}\n\n"
        "NEW MIDDLE PART OF THE DIALOGUE (сжать в summary):\n"
        f"{dialogue}\n\n"
        "Отвечай простым текстом, ровно тремя секциями (маркер — на отдельной "
        "строке, без кавычек, без JSON, без ```): \n"
        "===SUMMARY===\n"
        "обновлённый пересказ ВСЕЙ сжатой середины (предыдущий пересказ + новая "
        "часть), без потерь смысла\n"
        "===AGREEMENTS===\n"
        "- все конкретные договорённости, цифры, флаги и правила: старые + "
        "новые, без дублей; каждая строка начинается с дефиса\n"
        "===STYLE===\n"
        "ТОЛЬКО новые формулировки требований/ГОСТов и особенностей стиля, "
        "которых ещё нет в существующем блоке; пусто, если новых нет"
    )


# --- Разбор ответа в текстовом формате с маркерами секций -------------------
# JSON от локальных моделей хрупок: ```json-обёртки и «кривые» кавычки ломают
# json.loads(). Маркеры ===SUMMARY=== / ===AGREEMENTS=== / ===STYLE=== модель
# испортить практически не может, а если совсем ничего не распарсилось — весь
# очищенный текст уходит в summary, без падения с ошибкой 500.
_SECTION_RE = re.compile(
    r"^={2,}\s*(SUMMARY|AGREEMENTS|STYLE)\s*={2,}\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_THINK_PAIR_RE = re.compile(
    r"<\s*(think|thinking|reasoning)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_THINK_STRAY_RE = re.compile(r"</?\s*(?:think|thinking|reasoning)\b[^>]*/?>", re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*|\s*```\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*•—–]|\d+[.)])\s+")

_SECTION_KEYS = {"SUMMARY": "summary", "AGREEMENTS": "agreements", "STYLE": "styleAndRules"}


def _clean_llm_text(text: str) -> str:
    """Снимает <think>...</think>-мысли и markdown-ограждения ```...```."""
    cleaned = _THINK_PAIR_RE.sub("", text or "")
    cleaned = _THINK_STRAY_RE.sub("", cleaned)
    cleaned = _FENCE_RE.sub("", cleaned.strip())
    return cleaned.strip()


def _agreement_items(block: str) -> list[str]:
    items: list[str] = []
    for line in block.splitlines():
        line = _BULLET_RE.sub("", line.strip(), count=1).strip()
        if line:
            items.append(line)
    return items


def _sections_from_markers(cleaned: str) -> dict[str, str] | None:
    """Режет текст по маркерам; None, если ни одного маркера нет."""
    matches = list(_SECTION_RE.finditer(cleaned))
    if not matches:
        return None
    sections: dict[str, str] = {}
    for pos, match in enumerate(matches):
        key = _SECTION_KEYS[match.group(1).upper()]
        end = matches[pos + 1].start() if pos + 1 < len(matches) else len(cleaned)
        chunk = cleaned[match.end() : end].strip()
        if key in sections and chunk:
            sections[key] = f"{sections[key]}\n{chunk}".strip()
        else:
            sections.setdefault(key, chunk)
    return sections


def _sections_from_json(cleaned: str) -> dict[str, str] | None:
    """Запасной разбор, если модель всё же вернула JSON (не строгий, щадящий)."""
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    agreements = data.get("agreements")
    return {
        "summary": str(data.get("summary") or "").strip(),
        "agreements": "\n".join(
            f"- {item}" for item in (agreements if isinstance(agreements, list) else [])
            if str(item).strip()
        ),
        "styleAndRules": str(data.get("styleAndRules") or "").strip(),
    }


def _parse_llm_answer(text: str) -> dict[str, Any]:
    """Маркеры секций → JSON-фолбэк → весь текст в summary. Ошибок не бросает."""
    cleaned = _clean_llm_text(text)
    sections = _sections_from_markers(cleaned) or _sections_from_json(cleaned) or {}
    return {
        "summary": sections.get("summary") or ("" if sections else cleaned),
        "agreements": _agreement_items(sections.get("agreements", "")),
        "styleAndRules": sections.get("styleAndRules", ""),
    }


async def _ask_llm(messages: list[dict[str, str]]) -> str:
    settings = load_settings()
    base_url = str(settings.get("baseUrl") or "").strip()
    model = str(settings.get("model") or "").strip()
    if not model:
        raise CompactionError(
            "Модель не выбрана. Укажите модель локального API в настройках.", 400
        )
    content = ""
    async for event in stream_completion(
        base_url=base_url,
        api_key=str(settings.get("apiKey") or ""),
        model=model,
        messages=messages,
        # thinking_level="NONE" → reasoning_effort:"none" в запросе: модель не
        # тратит минуты на длинное мышление и быстро отвечает по каждому батчу.
        thinking_level="NONE",
        temperature=0.2,
        top_p=0.9,
        max_output_tokens=4096,
    ):
        if event.get("type") == "final":
            content = str(event.get("content") or "")
    return content


def _merge_agreements(old: list[str], new: Any) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item in list(old) + [
        str(x).strip() for x in (new if isinstance(new, list) else []) if str(x).strip()
    ]:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            merged.append(item)
    return merged


async def compact_chat(chat_id: str) -> dict[str, Any]:
    """Последовательные запросы к локальному LLM: обновляют summary, пополняют
    agreements и (при наличии вложений/образцов) дополняют styleAndRules.

    Берёт сообщения между Якорем (первые 2 сообщения) и Горячим хвостом
    (последние 8 сообщений), исключая закреплённые. Середина отправляется
    порциями (батчами): каждый батч вместе с текущим summary и системным
    промптом гарантированно <= ``MAX_COMPACT_PROMPT_TOKENS``, сырые
    base64-изображения в запрос не попадают ([Изображение]). Каждый следующий
    батч работает уже с накопленным результатом, поэтому договорённости и
    правила не теряются. Оригинальный чат не меняется.
    """
    raw = load_raw(chat_id)
    chunks = raw.get("chunkedPrompt", {}).get("chunks", [])
    messages = list(_iter_real_messages(chunks))
    if len(messages) <= ANCHOR_MESSAGES + HOT_TAIL_MESSAGES:
        raise CompactionError(
            "Сжимать нечего: в чате нет сообщений между якорем (первые "
            f"{ANCHOR_MESSAGES}) и горячим хвостом (последние {HOT_TAIL_MESSAGES})."
        )
    record = _load_record_or_empty(chat_id)
    pinned = set(record["pinnedIndices"])

    anchor_end = messages[ANCHOR_MESSAGES - 1][0]
    tail_start = messages[-HOT_TAIL_MESSAGES][0]
    start_after = max(anchor_end, record["compactedUntilIndex"])
    middle = [
        (index, chunk)
        for index, chunk in messages
        if start_after < index < tail_start and index not in pinned
    ]
    if not middle:
        raise CompactionError(
            "Новых сообщений для сжатия нет: всё между якорем и горячим хвостом "
            "уже сжато или закреплено."
        )

    attachments = _chat_attachments(raw)
    pending = list(middle)
    batch_count = 0
    while pending:
        batch = _next_batch(record, pending, attachments)
        if not batch:
            break
        batch_count += 1
        prompt = _build_llm_prompt(record, batch, attachments)
        answer = await _ask_llm(
            [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ]
        )
        data = _parse_llm_answer(answer)

        new_summary = str(data.get("summary") or "").strip()
        record["summary"] = new_summary or record["summary"]
        record["agreements"] = _merge_agreements(
            record["agreements"], data.get("agreements")
        )
        new_style = str(data.get("styleAndRules") or "").strip()
        if new_style:
            record["styleAndRules"] = (
                f"{record['styleAndRules']}\n\n{new_style}".strip()
                if record["styleAndRules"]
                else new_style
            )

    middle_tokens = sum(
        count_tokens(str(chunk.get("text") or "")) for _, chunk in middle
    )
    record["originalTokens"] += middle_tokens
    record["compactedTokens"] = (
        count_tokens(record["summary"])
        + sum(count_tokens(item) for item in record["agreements"])
        + count_tokens(record["styleAndRules"])
    )
    record["compactedUntilIndex"] = middle[-1][0]

    saved = save_compaction(chat_id, record)
    saved["compactedNowCount"] = len(middle)
    saved["compactionBatches"] = batch_count
    saved["skippedPinnedCount"] = len(pinned)
    return saved
