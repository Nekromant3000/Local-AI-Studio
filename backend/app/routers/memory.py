"""Шаг 6.2 — локальная база памяти чатов (SQLite FTS5 + эмбеддинги + реранкер).

Эндпоинты: статус базы, инкрементальная индексация, чёрный список чатов и
метки ответов ✅ («рабочее решение») / ❌ («неудачная попытка»).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from .. import rag_store
from ..utils import InvalidNameError

router = APIRouter(prefix="/api/memory", tags=["memory"])


class MemoryExcludeBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chat_id: str
    excluded: bool


class MemoryMarkBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chat_id: str
    frame_index: int
    status: str


@router.get("/status")
async def memory_status() -> dict[str, Any]:
    """Количество проиндексированных чатов/чанков и список excludedChatIds."""
    return await run_in_threadpool(rag_store.get_status)


@router.post("/reindex")
async def memory_reindex() -> dict[str, Any]:
    """Инкрементальная индексация всех чатов (по mtime файла)."""
    try:
        return await run_in_threadpool(rag_store.index_all_chats)
    except Exception as exc:  # noqa: BLE001 — индексация не должна ронять сервер
        raise HTTPException(500, f"Ошибка индексации: {exc}") from exc


@router.post("/exclude")
async def memory_exclude(payload: MemoryExcludeBody) -> dict[str, Any]:
    """Добавить/убрать чат из чёрного списка; при исключении — удалить его чанки."""
    try:
        return await run_in_threadpool(rag_store.set_excluded, payload.chat_id, payload.excluded)
    except InvalidNameError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/mark")
async def memory_mark(payload: MemoryMarkBody) -> dict[str, Any]:
    """Пометить ответ фрейма: verified ✅ / failed ❌ / neutral."""
    if payload.status not in rag_store.STATUS_VALUES:
        raise HTTPException(
            400,
            "Статус должен быть one of: " + ", ".join(rag_store.STATUS_VALUES),
        )
    try:
        return await run_in_threadpool(
            rag_store.mark, payload.chat_id, payload.frame_index, payload.status
        )
    except InvalidNameError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
