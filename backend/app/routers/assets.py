"""Local asset browser, thumbnails and temporary uploads."""

from __future__ import annotations

import base64
import io
import json
import mimetypes
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from ..attachments import (
    DOCUMENT_EXTENSIONS,
    IMAGE_EXTENSIONS,
    MIME_BY_EXT,
    TEXT_EXTENSIONS,
    VIDEO_EXTENSIONS,
    is_docx_attachment,
    resolve_local_name,
)
from ..config import ATTACHMENTS_DIR, CHAT_DIR, THUMB_DIR, UPLOAD_DIR
from ..docx import docx_bytes_to_markdown
from ..docx_preview import generate_docx_pages, generate_docx_thumbnail
from ..python_executor import is_safe_sandbox_path, sandbox_dir_for
from ..url_context import fetch_url_page, normalize_url
from ..utils import human_size, natural_key, sha1_hex

router = APIRouter(prefix="/api", tags=["assets"])

MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def _mime_for_path(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in MIME_BY_EXT:
        return MIME_BY_EXT[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _asset_kind(ext: str) -> str:
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return "document"


@router.post("/assets/upload")
async def upload_asset(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Файл больше 50 МБ")
    if not raw:
        raise HTTPException(400, "Пустой файл")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    temp_id = uuid.uuid4().hex
    target = UPLOAD_DIR / f"{temp_id}.bin"
    name = Path(file.filename or "file").name
    name = "".join(char for char in name if ord(char) >= 32)[:200] or "file"
    mime = file.content_type or _mime_for_path(Path(name))
    converted_from: str | None = None
    thumb_url: str | None = None
    asset_id: str | None = None
    original_size = len(raw)

    if is_docx_attachment(name, mime, raw):
        # В JSON чата кладём только извлечённый Markdown (GAS-совместимость);
        # исходный .docx храним локально в data/attachments.
        try:
            markdown = await run_in_threadpool(docx_bytes_to_markdown, raw)
        except Exception as exc:
            raise HTTPException(400, f"Не удалось прочитать документ .docx: {exc}") from exc
        if not markdown:
            raise HTTPException(400, "В документе .docx не найдено текста")
        markdown_bytes = markdown.encode("utf-8")
        # SHA-1 от base64 тех же байтов, что попадут в чат: тот же asset_id,
        # который attachment_meta вычислит позже прямо из JSON чата. Так
        # миниатюра находится без каких-либо нестандартных полей в GAS-JSON.
        asset_id = sha1_hex(base64.b64encode(markdown_bytes).decode("ascii"))
        ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        (ATTACHMENTS_DIR / f"{temp_id}.docx").write_bytes(raw)
        (ATTACHMENTS_DIR / f"{asset_id}.docx").write_bytes(raw)
        (ATTACHMENTS_DIR / f"{asset_id}.meta.json").write_text(
            json.dumps({"name": name, "size": original_size}, ensure_ascii=False),
            encoding="utf-8",
        )
        # Word COM → PDF → PyMuPDF; при недоступности Word — Pillow-превью
        # белого листа A4 с заголовком/строками/таблицами. Ошибка не ломает загрузку:
        # /assets/docx-thumb/{assetId} дорисует миниатюру при первом запросе.
        try:
            thumb_png = await run_in_threadpool(generate_docx_thumbnail, raw)
        except Exception:  # noqa: BLE001
            thumb_png = None
        if thumb_png:
            (ATTACHMENTS_DIR / f"{asset_id}.thumb.png").write_bytes(thumb_png)
        thumb_url = f"/api/assets/docx-thumb/{asset_id}"
        raw = markdown_bytes
        stem = name[: -len(Path(name).suffix)] if Path(name).suffix else name
        name = f"{stem}.md"
        mime = "text/markdown"
        converted_from = "docx"

    try:
        target.write_bytes(raw)
    except OSError as exc:
        raise HTTPException(500, f"Не удалось сохранить файл: {exc}") from exc
    result: dict[str, Any] = {
        "tempId": temp_id,
        "name": name,
        "mimeType": mime,
        "size": len(raw),
        "sizeLabel": human_size(len(raw)),
        "previewUrl": f"/api/uploads/{temp_id}",
    }
    if converted_from:
        result["convertedFrom"] = converted_from
        result["originalSize"] = original_size
    if asset_id:
        # фронтенд держит эти URL только в `_localAsset` (он вырезается при
        # сохранении), поэтому страницы всегда можно запросить по assetId
        result["assetId"] = asset_id
        result["docxUrl"] = f"/api/assets/docx-file/{asset_id}"
        result["docxPagesUrl"] = f"/api/assets/docx-pages/{asset_id}"
    if thumb_url:
        result["thumbUrl"] = thumb_url
    return result


class ExtractUrlRequest(BaseModel):
    url: str
    force: bool = False


@router.post("/assets/extract-url")
async def extract_url(payload: ExtractUrlRequest) -> dict[str, Any]:
    normalized = normalize_url(payload.url)
    if not normalized:
        raise HTTPException(400, "Некорректный URL")
    record = await run_in_threadpool(fetch_url_page, normalized, payload.force)
    if record.get("error"):
        return {"ok": False, "error": record["error"], "record": None}
    record.pop("textFull", None)
    return {"ok": True, "record": {**record, "textLength": len(record.get("text") or "")}}


@router.get("/uploads/{temp_id}")
def get_upload(temp_id: str) -> FileResponse:
    if not re.fullmatch(r"[a-f0-9]{32}", temp_id):
        raise HTTPException(404, "Файл не найден")
    path = (UPLOAD_DIR / f"{temp_id}.bin").resolve()
    if not path.is_file():
        raise HTTPException(404, "Файл не найден")
    return FileResponse(path, media_type=_mime_for_path(path), headers={"Cache-Control": "no-store"})


DOCX_ASSET_RE = re.compile(r"[a-f0-9]{40}")


@router.get("/sandbox/{chat_id}/{filename:path}")
def get_sandbox_file(chat_id: str, filename: str, download: bool = False) -> FileResponse:
    """Файл, созданный Python-скриптом в песочнице чата (Шаг 7.1).

    Отдаём только файлы строго внутри ``data/sandbox/{chat_id}/``; служебные
    артефакты выполнения (скрипт, логи, ``__chart_*``) скрыты.
    """
    sandbox = sandbox_dir_for(chat_id)
    if sandbox is None or not sandbox.is_dir():
        raise HTTPException(404, "Песочница не найдена")
    name = filename.replace("\\", "/")
    if not name or name.startswith("/") or name.split("/")[-1].startswith("__"):
        raise HTTPException(404, "Файл не найден")
    path = sandbox / name
    try:
        resolved = path.resolve()
    except OSError:
        raise HTTPException(404, "Файл не найден")
    if not resolved.is_file() or not is_safe_sandbox_path(resolved, sandbox.resolve()):
        raise HTTPException(404, "Файл не найден")
    return FileResponse(
        resolved,
        media_type=_mime_for_path(resolved),
        filename=resolved.name if download else None,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/assets/docx-thumb/{asset_id}")
def get_docx_thumb(asset_id: str) -> FileResponse:
    """PNG-миниатюра первой страницы .docx из data/attachments.

    Генерируется один раз при первом запросе (Word COM → PDF → PyMuPDF,
    fallback — Pillow), далее отдаётся кэш ``{assetId}.thumb.png``.
    """
    if not DOCX_ASSET_RE.fullmatch(asset_id):
        raise HTTPException(404, "Миниатюра не найдена")
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    thumb = ATTACHMENTS_DIR / f"{asset_id}.thumb.png"
    if not thumb.is_file():
        source = ATTACHMENTS_DIR / f"{asset_id}.docx"
        if not source.is_file():
            raise HTTPException(404, "Миниатюра не найдена")
        png = generate_docx_thumbnail(source.read_bytes())
        if not png:
            raise HTTPException(415, "Не удалось построить миниатюру")
        thumb.write_bytes(png)
    return FileResponse(thumb, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


def _render_and_cache_pages(asset_id: str) -> tuple[int, str]:
    """Рендер + кэш всех страниц .docx в data/attachments.

    Пишет ``{assetId}.page{N}.png`` (N с 0) и манифест ``{assetId}.pages.json``
    с числом страниц и источником (``word`` — Word COM + PyMuPDF, ``pillow`` —
    фолбэк по содержимому). Возвращает ``(количество_страниц, источник)``.
    """
    source = ATTACHMENTS_DIR / f"{asset_id}.docx"
    if not source.is_file():
        raise HTTPException(404, "Документ не найден")
    pages = generate_docx_pages(source.read_bytes())
    if not pages:
        raise HTTPException(415, "Не удалось построить предпросмотр страниц")
    for index, png in enumerate(pages):
        (ATTACHMENTS_DIR / f"{asset_id}.page{index}.png").write_bytes(png)
    origin = "pillow" if len(pages) == 1 else "word"
    (ATTACHMENTS_DIR / f"{asset_id}.pages.json").write_text(
        json.dumps({"count": len(pages), "source": origin}, ensure_ascii=False),
        encoding="utf-8",
    )
    return len(pages), origin


def _pages_manifest(asset_id: str) -> tuple[int, str] | None:
    """Читает кэш-манифест страниц; ``None`` если часть PNG отсутствует."""
    manifest = ATTACHMENTS_DIR / f"{asset_id}.pages.json"
    if not manifest.is_file():
        return None
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
        count = int(raw.get("count") or 0)
        origin = str(raw.get("source") or "word")
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    if count <= 0:
        return None
    for index in range(count):
        if not (ATTACHMENTS_DIR / f"{asset_id}.page{index}.png").is_file():
            return None
    return count, origin


@router.get("/assets/docx-pages/{asset_id}")
def get_docx_pages(asset_id: str) -> dict[str, Any]:
    """Список полноэкранных PNG-страниц .docx (~1100px, до 15 страниц).

    Генерируется один раз при первом запросе (Word COM → PDF → PyMuPDF,
    фолбэк — Pillow), далее страницы и манифест отдаются из кэша.
    """
    if not DOCX_ASSET_RE.fullmatch(asset_id):
        raise HTTPException(404, "Документ не найден")
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    cached = _pages_manifest(asset_id)
    if cached:
        count, origin = cached
    else:
        count, origin = _render_and_cache_pages(asset_id)
    return {
        "assetId": asset_id,
        "count": count,
        "source": origin,
        "pages": [
            {
                "index": index,
                "url": f"/api/assets/docx-page/{asset_id}/{index}",
            }
            for index in range(count)
        ],
    }


@router.get("/assets/docx-page/{asset_id}/{page}")
def get_docx_page(asset_id: str, page: int) -> FileResponse:
    """Отдельная PNG-страница предпросмотра .docx из кэша."""
    if not DOCX_ASSET_RE.fullmatch(asset_id) or page < 0:
        raise HTTPException(404, "Страница не найдена")
    png = ATTACHMENTS_DIR / f"{asset_id}.page{page}.png"
    if not png.is_file():
        # страницы ещё не рендерились — рендерим по запросу
        if _pages_manifest(asset_id) is None:
            _render_and_cache_pages(asset_id)
        if not png.is_file():
            raise HTTPException(404, "Страница не найдена")
    return FileResponse(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/assets/docx-file/{asset_id}")
def get_docx_file(asset_id: str, download: bool = False) -> FileResponse:
    """Оригинальный .docx (в JSON чата хранится только извлечённый текст)."""
    if not DOCX_ASSET_RE.fullmatch(asset_id):
        raise HTTPException(404, "Файл не найден")
    path = ATTACHMENTS_DIR / f"{asset_id}.docx"
    if not path.is_file():
        raise HTTPException(404, "Файл не найден")
    filename = path.name
    try:
        meta = json.loads((ATTACHMENTS_DIR / f"{asset_id}.meta.json").read_text(encoding="utf-8"))
        if isinstance(meta, dict) and meta.get("name"):
            filename = str(meta["name"])
    except (OSError, json.JSONDecodeError):
        pass
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=filename if download else None,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/assets/local")
def list_local_assets(
    q: str = "",
    kind: str = Query(default="image", pattern="^(image|document|video|all)$"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=120, ge=1, le=240),
) -> dict[str, Any]:
    if not CHAT_DIR.is_dir():
        return {"items": [], "total": 0, "offset": offset, "limit": limit, "folder": str(CHAT_DIR)}

    needle = q.casefold().strip()
    items: list[dict[str, Any]] = []
    for entry in os.scandir(CHAT_DIR):
        try:
            if not entry.is_file(follow_symlinks=False) or entry.name.startswith("."):
                continue
        except OSError:
            continue
        path = Path(entry.path)
        ext = path.suffix.lower()
        item_kind = _asset_kind(ext)
        if kind != "all" and item_kind != kind:
            continue
        if not ext or ext == ".tmp":
            continue
        if needle and needle not in entry.name.casefold():
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        encoded = quote(entry.name, safe="")
        items.append(
            {
                "name": entry.name,
                "kind": item_kind,
                "mimeType": _mime_for_path(path),
                "size": stat.st_size,
                "sizeLabel": human_size(stat.st_size),
                "mtime": datetime.fromtimestamp(
                    stat.st_mtime, tz=timezone.utc
                ).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "fileUrl": f"/api/assets/local/file?name={encoded}",
                "thumbUrl": f"/api/assets/local/thumb?name={encoded}&w=280"
                if item_kind == "image"
                else None,
                "isText": ext in TEXT_EXTENSIONS,
            }
        )
    items.sort(key=lambda item: natural_key(item["name"]))
    total = len(items)
    return {
        "items": items[offset : offset + limit],
        "total": total,
        "offset": offset,
        "limit": limit,
        "folder": str(CHAT_DIR),
    }


@router.get("/assets/local/file")
def get_local_file(name: str, download: bool = False) -> FileResponse:
    safe = resolve_local_name(name)
    if not safe:
        raise HTTPException(404, "Файл не найден в папке GAS")
    path = CHAT_DIR / safe
    return FileResponse(
        path,
        media_type=_mime_for_path(path),
        filename=path.name if download else None,
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/assets/local/thumb")
def get_local_thumb(name: str, w: int = Query(default=280, ge=80, le=800)) -> Response:
    safe = resolve_local_name(name)
    if not safe:
        raise HTTPException(404, "Файл не найден")
    path = CHAT_DIR / safe
    if path.suffix.lower() not in IMAGE_EXTENSIONS:
        raise HTTPException(415, "Это не изображение")
    stat = path.stat()
    key = f"{abs(hash((safe, stat.st_mtime_ns, w)))}-{w}.jpg"
    cache = THUMB_DIR / key
    if cache.is_file():
        return FileResponse(cache, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
    try:
        from PIL import Image, ImageOps

        with Image.open(path) as image:
            image = ImageOps.exif_transpose(image)
            image.thumbnail((w, w), Image.Resampling.LANCZOS)
            if image.mode in ("RGBA", "LA", "P"):
                background = Image.new("RGB", image.size, (255, 255, 255))
                converted = image.convert("RGBA")
                background.paste(converted, mask=converted.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
            THUMB_DIR.mkdir(parents=True, exist_ok=True)
            temp = THUMB_DIR / f".{uuid.uuid4().hex}.tmp"
            image.save(temp, format="JPEG", quality=82, optimize=True)
            os.replace(temp, cache)
    except Exception:
        return FileResponse(path, media_type=_mime_for_path(path))
    return FileResponse(cache, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
