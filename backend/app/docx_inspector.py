"""Шаг 8.2 — структурный «рентген» .docx для точной вёрстки по ГОСТу.

Модуль читает РЕАЛЬНУЮ структуру документа (python-docx + zipfile + Pillow),
ничего не теряя и не изменяя файл:

* ``inspect_docx(path)`` — поля страницы (мм), ориентация, нижний колонтитул и
  поле ``PAGE`` (номер страницы), основной шрифт/размер, межстрочный интервал,
  абзацный отступ (см), выравнивание, карта заголовков с индексами абзацев,
  число таблиц и полный список картинок ``word/media/*`` (пиксели, см, подписи).
* ``count_docx_pages(path)`` — ТОЧНОЕ число страниц, если доступен офисный
  пакет: Microsoft Word (COM/``win32com``) или LibreOffice (``soffice`` → PDF);
  иначе — расчётное по символам (~1800–2000 знаков на страницу для 14 pt с
  интервалом 1.5, с поправкой на поля и шрифт) и пометкой ``estimated: true``.
* ``inspect_docx_bytes(data)`` / ``format_docx_passport(info)`` — «Паспорт
  документа» для вложений чата (см. ``attachments.build_docx_passport``).

Модуль самодостаточен (тянет только python-docx; Pillow/Word/soffice — опции)
и доступен Python-скриптам песочницы: ``backend`` добавляется в ``PYTHONPATH``
в ``python_executor.py``, поэтому в скрипте работает
``from app.docx_inspector import inspect_docx, count_docx_pages``.
"""

from __future__ import annotations

import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

EMU_PER_CM = 360000

# VML (легендарный формат картинок w:pict → v:imagedata) отсутствует в nsmap
# python-docx, поэтому эти URI используются напрямую через lxml-теги.
_VML_IMAGEDATA_TAG = "{urn:schemas-microsoft-com:vml}imagedata"
_RELATION_ID_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

_HEADING_RE = re.compile(r"^(?:heading|заголовок)\s*(\d)", re.IGNORECASE)
_TITLE_STYLES = {"title", "título", "заголовок"}
_CAPTION_STYLES = ("caption", "название", "подпись", "imagem")
# Подпись картинки/таблицы по началу текста (ГОСТ: «Рисунок 1 — …», «Таблица 2 — …»).
_CAPTION_RE = re.compile(
    r"^(рисунок|рис\.|fig(?:ure)?\.?\s*\d|таблица|table\s*\d|иллюстрац|график|схема)",
    re.IGNORECASE,
)

_ALIGNMENT_LABELS = {
    "LEFT": "по левому краю",
    "CENTER": "по центру",
    "RIGHT": "по правому краю",
    "JUSTIFY": "по ширине",
    "DISTRIBUTE": "по ширине (распределение)",
    "inherit": "по стилю",
}

_SOFFICE_CANDIDATES = (
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
)

WD_STATISTIC_PAGES = 2  # Word: ComputeStatistics(wdStatisticPages)
SOFFICE_TIMEOUT_SEC = 90


# ─────────────────────────────────────────────────────────────────────────────
# Мелкие хелперы
# ─────────────────────────────────────────────────────────────────────────────


def _mm(value: Any) -> float | None:
    """python-docx Length → миллиметры (или ``None``)."""
    if value is None:
        return None
    try:
        return round(float(value.mm), 1)
    except Exception:
        return None


def _cm(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value.cm), 2)
    except Exception:
        return None


def _top(counter: Counter):
    pair = counter.most_common(1)
    return pair[0][0] if pair else None


def _heading_level(style_name: str) -> int | None:
    """Уровень заголовка по имени стиля (в т. ч. русских сборок Word)."""
    if not style_name:
        return None
    match = _HEADING_RE.match(style_name)
    if match:
        return min(max(int(match.group(1)), 1), 6)
    if style_name.lower() in _TITLE_STYLES:
        return 1
    return None


def _style_name(paragraph: Paragraph) -> str:
    try:
        return str(paragraph.style.name or "") if paragraph.style is not None else ""
    except Exception:
        return ""


def _iter_body(document: Document) -> list[tuple[str, Any]]:
    """Абзацы и таблицы тела документа в исходном порядке: ``[("p"|"tbl", obj)]``."""
    items: list[tuple[str, Any]] = []
    for child in document.element.body.iterchildren():
        if child.tag == qn("w:p"):
            items.append(("p", Paragraph(child, document)))
        elif child.tag == qn("w:tbl"):
            items.append(("tbl", Table(child, document)))
    return items


# ─────────────────────────────────────────────────────────────────────────────
# Параметры страницы, колонтитулы
# ─────────────────────────────────────────────────────────────────────────────


def _footer_info(section: Any) -> dict[str, Any]:
    info: dict[str, Any] = {"hasFooter": False, "hasPageNumber": False, "text": ""}
    try:
        footer = section.footer
        element = footer._element
    except Exception:
        return info
    try:
        texts = [p.text.strip() for p in footer.paragraphs if p.text.strip()]
    except Exception:
        texts = []
    has_page = False
    for instr in element.iter(qn("w:instrText")):
        if instr.text and "PAGE" in instr.text:
            has_page = True
            break
    if not has_page:
        for fld in element.iter(qn("w:fldSimple")):
            if "PAGE" in (fld.get(qn("w:instr")) or ""):
                has_page = True
                break
    has_drawing = (
        next(element.iter(qn("w:drawing")), None) is not None
        or next(element.iter(qn("w:pict")), None) is not None
    )
    info["hasPageNumber"] = has_page
    info["hasFooter"] = bool(texts) or has_page or has_drawing
    info["text"] = " | ".join(texts)[:120]
    return info


def _page_setup(document: Document) -> dict[str, Any]:
    sections: list[dict[str, Any]] = []
    for section in document.sections:
        width_mm = _mm(getattr(section, "page_width", None))
        height_mm = _mm(getattr(section, "page_height", None))
        orientation = (
            "landscape"
            if width_mm and height_mm and width_mm > height_mm
            else "portrait"
        )
        margins = {
            "top": _mm(section.top_margin),
            "bottom": _mm(section.bottom_margin),
            "left": _mm(section.left_margin),
            "right": _mm(section.right_margin),
            "header": _mm(getattr(section, "header_distance", None)),
            "footer": _mm(getattr(section, "footer_distance", None)),
        }
        text_width = text_height = None
        if width_mm and margins["left"] is not None and margins["right"] is not None:
            text_width = round(width_mm - margins["left"] - margins["right"], 1)
        if height_mm and margins["top"] is not None and margins["bottom"] is not None:
            text_height = round(height_mm - margins["top"] - margins["bottom"], 1)
        sections.append(
            {
                "pageSizeMm": {"width": width_mm, "height": height_mm},
                "orientation": orientation,
                "marginsMm": margins,
                "textAreaMm": {"width": text_width, "height": text_height},
                "footer": _footer_info(section),
            }
        )
    return {"count": len(sections), "primary": sections[0] if sections else {}, "sections": sections}


# ─────────────────────────────────────────────────────────────────────────────
# Стили и отступы (взвешенная мода по длине текста)
# ─────────────────────────────────────────────────────────────────────────────


def _default_font(document: Document) -> tuple[str | None, float | None]:
    try:
        normal = document.styles["Normal"]
        size = normal.font.size.pt if normal.font.size else None
        return normal.font.name, size
    except Exception:
        return None, None


def _style_profile(document: Document) -> dict[str, Any]:
    default_name, default_size = _default_font(document)
    fonts: Counter = Counter()
    sizes: Counter = Counter()
    spacings: Counter = Counter()
    spacing_rules: Counter = Counter()
    indents: Counter = Counter()
    alignments: Counter = Counter()

    paragraph_count = 0
    for kind, item in _iter_body(document):
        if kind != "p":
            continue
        paragraph_count += 1
        weight = max(1, len(item.text))
        fmt = item.paragraph_format

        align = fmt.alignment
        raw_align = align.name if align is not None else "inherit"
        alignments[raw_align] += weight

        indent_cm = _cm(fmt.first_line_indent)
        if indent_cm:
            indents[indent_cm] += weight

        line_spacing = fmt.line_spacing
        if line_spacing is not None:
            if isinstance(line_spacing, float):
                spacings[round(line_spacing, 2)] += weight
                spacing_rules["multiple"] += weight
            elif hasattr(line_spacing, "pt"):  # фиксированный шаг (Length)
                base = default_size or 12.0
                spacings[round(float(line_spacing.pt) / base, 2)] += weight
                spacing_rules["fixed"] += weight

        for run in item.runs:
            run_len = max(1, len(run.text))
            name = run.font.name or default_name
            if name:
                fonts[name] += run_len
            if run.font.size is not None:
                try:
                    sizes[round(float(run.font.size.pt), 1)] += run_len
                except Exception:
                    pass
        if not item.runs and default_name:
            fonts[default_name] += weight

    font_name = _top(fonts) or default_name
    size_pt = _top(sizes) or default_size
    return {
        "fontName": font_name or "—",
        "sizePt": size_pt or 12.0,
        "lineSpacing": _top(spacings) or 1.0,
        "lineSpacingRule": _top(spacing_rules) or "multiple",
        "firstLineIndentCm": _top(indents) or 0.0,
        "alignment": _top(alignments) or "inherit",
        "alignmentLabel": _ALIGNMENT_LABELS.get(_top(alignments) or "inherit", "по стилю"),
        "paragraphCount": paragraph_count,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Карта структуры: заголовки, таблицы, картинки word/media/*
# ─────────────────────────────────────────────────────────────────────────────


def _media_files(path: Path) -> dict[str, dict[str, Any]]:
    """``{archivePath: {bytes, pixels}}`` для всех ``word/media/*`` архива OOXML."""
    out: dict[str, dict[str, Any]] = {}
    try:
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if not name.startswith("word/media/"):
                    continue
                try:
                    data = archive.read(name)
                except OSError:
                    continue
                entry: dict[str, Any] = {"bytes": len(data), "pixels": None}
                try:
                    from PIL import Image

                    with Image.open(io.BytesIO(data)) as image:
                        entry["pixels"] = [image.width, image.height]
                except Exception:
                    pass
                out[name] = entry
    except (OSError, zipfile.BadZipFile):
        pass
    return out


def _rel_archive_path(rel_id: Any, document: Document) -> str | None:
    """Путь файла в OOXML-архиве (``word/media/...``) по relationship-id."""
    if not rel_id:
        return None
    try:
        rel = document.part.rels[rel_id]
        partname = getattr(rel, "target_partname", None)
        if partname is not None:
            return str(partname).lstrip("/")
        if not rel.is_external:
            # относительный ref ("media/image1.png") резолвим от папки part'а ("word")
            ref = str(rel.target_ref)
            base = str(document.part.partname).rsplit("/", 1)[0].lstrip("/")
            return f"{base}/{ref}" if base else ref
    except Exception:
        return None
    return None


def _drawing_images(drawing: Any, document: Document) -> list[dict[str, Any]]:
    """Карточка(и) картинок из одного ``w:drawing``: размеры в см + файл архива."""
    entries: list[dict[str, Any]] = []
    extent = None
    for node in drawing.iter(qn("wp:extent")):
        extent = node
        break
    display_cm: tuple[float, float] | None = None
    if extent is not None:
        try:
            display_cm = (
                round(int(extent.get("cx")) / EMU_PER_CM, 2),
                round(int(extent.get("cy")) / EMU_PER_CM, 2),
            )
        except (TypeError, ValueError):
            display_cm = None
    for blip in drawing.iter(qn("a:blip")):
        embed = blip.get(qn("r:embed")) or blip.get(qn("r:link"))
        entries.append({"archive": _rel_archive_path(embed, document), "displayCm": display_cm})
    if not entries and display_cm:
        entries.append({"archive": None, "displayCm": display_cm})
    return entries


def _pict_images(pict: Any, document: Document) -> list[dict[str, Any]]:
    """Карточки картинок старого VML-формата (``w:pict`` → ``v:imagedata``)."""
    entries: list[dict[str, Any]] = []
    for img in pict.iter(_VML_IMAGEDATA_TAG):
        archive = _rel_archive_path(img.get(_RELATION_ID_ATTR), document)
        entries.append({"archive": archive, "displayCm": None})
    return entries


def _image_card(
    paragraph_index: int | None,
    card: dict[str, Any],
    media: dict[str, dict[str, Any]],
    caption: str | None = None,
    source: str = "body",
) -> dict[str, Any]:
    """Единый формат карточки картинки для карты структуры."""
    media_info = media.get(card.get("archive") or "", {})
    return {
        "paragraphIndex": paragraph_index,
        "archive": card.get("archive"),
        "pixels": media_info.get("pixels"),
        "bytes": media_info.get("bytes"),
        "displayCm": list(card["displayCm"]) if card.get("displayCm") else None,
        "caption": caption,
        "source": source,
    }


def _looks_like_caption(paragraph: Paragraph | None) -> str | None:
    if paragraph is None:
        return None
    text = paragraph.text.strip()
    if not text:
        return None
    style = _style_name(paragraph).lower()
    if any(marker in style for marker in _CAPTION_STYLES) or _CAPTION_RE.match(text):
        return text[:160]
    return None


def _structure_map(document: Document, media: dict[str, dict[str, Any]]) -> dict[str, Any]:
    headings: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    table_count = 0
    text_chars = 0
    paragraph_index = 0
    items = _iter_body(document)

    for position, (kind, item) in enumerate(items):
        if kind == "p":
            paragraph_index += 1
            text_chars += len(item.text)
            style = _style_name(item)
            level = _heading_level(style)
            if level and item.text.strip():
                headings.append(
                    {
                        "paragraphIndex": paragraph_index,
                        "level": level,
                        "style": style,
                        "text": item.text.strip()[:120],
                    }
                )
            element = item._element
            cards: list[dict[str, Any]] = []
            for drawing in element.iter(qn("w:drawing")):
                cards.extend(_drawing_images(drawing, document))
            for pict in element.iter(qn("w:pict")):
                cards.extend(_pict_images(pict, document))
            if not cards:
                continue
            caption = _looks_like_caption(item) or _looks_like_caption(
                items[position + 1][1]
                if position + 1 < len(items) and items[position + 1][0] == "p"
                else None
            )
            if caption and caption.strip() == item.text.strip():
                # подпись в том же абзаце, что и картинка, — не дублируем текст
                pass
            for card in cards:
                images.append(_image_card(paragraph_index, card, media, caption))
        else:
            table_count += 1
            try:
                for row in item.rows:
                    for cell in row.cells:
                        text_chars += len(cell.text)
            except Exception:
                pass
            # Картинки, вставленные внутрь ячеек таблицы, тоже попадают в карту.
            element = item._element
            for drawing in element.iter(qn("w:drawing")):
                for card in _drawing_images(drawing, document):
                    images.append(_image_card(paragraph_index, card, media, source="table"))
            for pict in element.iter(qn("w:pict")):
                for card in _pict_images(pict, document):
                    images.append(_image_card(paragraph_index, card, media, source="table"))

    referenced = {image["archive"] for image in images if image["archive"]}
    orphan_media = [name for name in sorted(media) if name not in referenced]
    # Гарантируем ненулевую карту картинок по word/media/*: изображения из
    # колонтитулов/текстовых полей, не найденные в XML тела, добавляем карточками
    # из архива (source="media") — счётчик «картинок» в паспорте не обнуляется.
    for name in sorted(media):
        if name in referenced:
            continue
        referenced.add(name)
        images.append(
            _image_card(
                None,
                {"archive": name, "displayCm": None},
                media,
                source="media",
            )
        )
    try:
        inline_shapes = len(document.inline_shapes)
    except Exception:
        inline_shapes = 0
    return {
        "paragraphCount": paragraph_index,
        "tableCount": table_count,
        "headingCount": len(headings),
        "headings": headings,
        "imageCount": len(images),
        "inlineShapeCount": inline_shapes,
        "images": images,
        "mediaFiles": [
            {"archive": name, "pixels": info.get("pixels"), "bytes": info.get("bytes")}
            for name, info in sorted(media.items())
        ],
        "orphanMediaFiles": orphan_media,
        "textChars": text_chars,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Оценка и точный подсчёт страниц
# ─────────────────────────────────────────────────────────────────────────────


def _estimate_pages(styles: dict[str, Any], page_setup: dict[str, Any], text_chars: int) -> dict[str, Any]:
    """Расчётное число страниц: ~1900 знаков на стр. для 14 pt / 1.5 (ГОСТ),
    с поправкой на фактический шрифт, интервал и размеры полосы набора."""
    font = float(styles.get("sizePt") or 14.0)
    spacing = float(styles.get("lineSpacing") or 1.5)
    area = ((page_setup.get("primary") or {}).get("textAreaMm")) or {}
    width = float(area.get("width") or 165.0)
    height = float(area.get("height") or 247.0)
    chars_per_page = (
        1900.0
        * (14.0 / max(font, 6.0)) ** 2
        * (1.5 / max(spacing, 0.5))
        * (width / 165.0)
        * (height / 247.0)
    )
    chars_per_page = max(900, min(4500, int(round(chars_per_page))))
    pages = max(1, math.ceil(max(0, text_chars) / chars_per_page)) if text_chars else 1
    return {
        "pages": pages,
        "estimated": True,
        "method": "estimate",
        "charsPerPage": chars_per_page,
        "textChars": text_chars,
    }


def _count_with_word(path: Path) -> int | None:
    """Точное число страниц через COM Microsoft Word (``win32com``).

    Вызов почти всегда приходит из рабочего потока FastAPI (``asyncio.to_thread``),
    где COM изначально не инициализирован: без ``pythoncom.CoInitialize()``
    ``DispatchEx("Word.Application")`` падает с CO_E_NOTINITIALIZED, и
    ``count_docx_pages`` срывается в приблизительную оценку (``estimated: true``).
    Поэтому инициализация и ``CoUninitialize()`` строго спарены и выполнены на
    всех путях выхода (в т. ч. при исключениях), а освобождение COM-ссылок — до
    ``CoUninitialize``, иначе сборщик мусора дёргает мёртвое apartment.

    ``DisplayAlerts = 0`` и ``Open(..., ReadOnly=True, AddToRecentFiles=False)``
    гарантируют подсчёт даже когда файл уже открыт пользователем в Word
    (замок ``~$…docx``): Word не показывает диалог блокировки и открывает
    копию только для чтения. Если файл УДЕРЖАН живым Word-экземпляром, сначала
    пробуем ``GetActiveObject`` + ``GetOpenDocumentByName`` — страницы берутся
    из уже открытого документа, без повторного ``Open`` (иначе новый экземпляр
    зависает на модальном «файл занят»). Путь сюда приходит уже абсолютным
    (см. :func:`count_docx_pages`), т. к. относительные пути Word резолвит от
    своего каталога; Unicode/кириллица в pywin32 передаются как есть.
    """
    try:
        import pythoncom
        import win32com.client
    except Exception:
        return None
    word = None
    doc = None
    com_initialized = False
    try:
        try:
            pythoncom.CoInitialize()
            com_initialized = True
        except Exception:
            # Поток уже инициализирован в другом режиме (RPC_E_CHANGED_MODE) —
            # работаем как есть, снимать apartment в этом случае нельзя.
            com_initialized = False
        # 1) Документ УЖЕ открыт в работающем Word (пользователя или другой
        # сессии): берём точное число страниц из ЖИВОГО документа. Новый
        # автоматизированный экземпляр при Open занятого файла показывает
        # модальный диалог «файл занят», который вешает Documents.Open
        # намертво (диалог не подавляется DisplayAlerts=0). Совпаечение —
        # перебором Documents по нормализованному FullName: GetOpenDocumentByName
        # не всегда резолвит полный путь (папки с кириллицей/пробелами).
        try:
            running = win32com.client.GetActiveObject("Word.Application")
            target = os.path.normcase(os.path.abspath(str(path)))
            for i in range(1, int(running.Documents.Count) + 1):
                candidate = running.Documents.Item(i)
                try:
                    full_name = os.path.normcase(str(candidate.FullName))
                except Exception:
                    continue
                if full_name != target:
                    continue
                pages = int(candidate.ComputeStatistics(WD_STATISTIC_PAGES))
                if pages > 0:
                    return pages  # к чужому экземпляру не «прикасаемся»: без Quit/Close
                break
        except Exception:
            pass  # Word не запущен или документ не открыт — открываем сами
        # 2) Файл свободен — открываем в изолированном экземпляре только для чтения.
        word = win32com.client.DispatchEx("Word.Application")
        for attr, value in (
            ("Visible", False),
            ("DisplayAlerts", 0),
            ("AutomationSecurity", 3),
        ):
            try:
                setattr(word, attr, value)
            except Exception:
                pass
        doc = word.Documents.Open(str(path), ReadOnly=True, AddToRecentFiles=False, Visible=False)
        try:
            doc.Repaginate()  # полный перенос по страницам — ComputeStatistics точен
        except Exception:
            pass
        pages = int(doc.ComputeStatistics(WD_STATISTIC_PAGES))
        return pages if pages > 0 else None
    except Exception:
        return None
    finally:
        if doc is not None:
            try:
                doc.Close(False)
            except Exception:
                pass
            doc = None
        if word is not None:
            try:
                word.Quit()
            except Exception:
                pass
            word = None
        if com_initialized:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


def _find_soffice() -> str | None:
    exe = shutil.which("soffice") or shutil.which("soffice.exe")
    if exe:
        return exe
    for candidate in _SOFFICE_CANDIDATES:
        try:
            if Path(candidate).is_file():
                return candidate
        except OSError:
            continue
    return None


def _pdf_page_count(data: bytes) -> int | None:
    try:
        import fitz  # PyMuPDF

        with fitz.open("pdf", data) as pdf:
            return int(pdf.page_count) or None
    except Exception:
        pass
    try:
        total = data.count(b"/Type /Page") - data.count(b"/Type /Pages")
        return total if total > 0 else None
    except Exception:
        return None


def _count_with_soffice(soffice: str, path: Path) -> int | None:
    """Точное число страниц через LibreOffice: ``soffice --convert-to pdf``."""
    try:
        with tempfile.TemporaryDirectory(prefix="las-docx-") as tmp:
            subprocess.run(
                [
                    soffice,
                    "--headless",
                    "--norestore",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    tmp,
                    str(path),
                ],
                timeout=SOFFICE_TIMEOUT_SEC,
                capture_output=True,
            )
            pdf = Path(tmp) / f"{path.stem}.pdf"
            if not pdf.is_file():
                return None
            return _pdf_page_count(pdf.read_bytes())
    except Exception:
        return None


def count_docx_pages(path: str) -> dict[str, Any]:
    """Число страниц .docx: точное через Word COM или LibreOffice, иначе —
    расчётное (``estimated: true``) по символам (~1800–2000 зн./стр. для
    14 pt с интервалом 1.5 с поправкой на поля/шрифт/интервал).

    Путь ВСЕГДА приводится к абсолютному (``os.path.abspath``): Word COM
    резолвит относительные пути от СОБСТВЕННОГО текущего каталога, а не от
    ``os.getcwd()`` Python-процесса, поэтому ``count_docx_pages("файл.docx")``
    иначе падал с COM-ошибкой и срывался в ``estimated: true``. Абсолютный
    путь + ``ReadOnly=True`` (см. :func:`_count_with_word`) корректно работают
    и с кириллицей (``C:\\Users\\Nekromant\\Documents\\КУРСАЧ_ЕГОРА\\…``),
    и когда файл уже открыт пользователем в Word (замок ``~$…docx``)."""
    abs_path = os.path.abspath(os.path.expanduser(str(path)))
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"Файл не найден: {abs_path}")
    resolved = Path(abs_path)
    pages = _count_with_word(resolved)
    if pages is not None:
        return {"pages": pages, "estimated": False, "method": "word"}
    soffice = _find_soffice()
    if soffice:
        pages = _count_with_soffice(soffice, resolved)
        if pages is not None:
            return {"pages": pages, "estimated": False, "method": "libreoffice"}
    document = Document(str(resolved))
    items = _structure_map(document, {})
    return _estimate_pages(_style_profile(document), _page_setup(document), items["textChars"])


# ─────────────────────────────────────────────────────────────────────────────
# Публичный API
# ─────────────────────────────────────────────────────────────────────────────


def inspect_docx(path: str) -> dict[str, Any]:
    """Полный «рентген» .docx: страница/поля/колонтитулы, стили, структура,
    картинки и оценка страниц (без запуска Word — быстрый, только чтение)."""
    resolved = Path(str(path)).expanduser()
    if not resolved.is_file():
        raise FileNotFoundError(f"Файл не найден: {resolved}")
    document = Document(str(resolved))
    media = _media_files(resolved)
    page_setup = _page_setup(document)
    styles = _style_profile(document)
    structure = _structure_map(document, media)
    return {
        "file": str(resolved),
        "sizeBytes": resolved.stat().st_size,
        "pageSetup": page_setup,
        "styles": styles,
        "structure": structure,
        "pages": _estimate_pages(styles, page_setup, structure["textChars"]),
    }


def inspect_docx_bytes(data: bytes, *, count_pages: bool = False) -> dict[str, Any]:
    """То же, что :func:`inspect_docx`, но из байтов (временный файл).
    ``count_pages=True`` — точный подсчёт страниц офисным пакетом."""
    resolved: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as handle:
            handle.write(data)
            resolved = Path(handle.name)
        info = inspect_docx(str(resolved))
        if count_pages:
            info["pages"] = count_docx_pages(str(resolved))
        return info
    finally:
        if resolved is not None:
            try:
                resolved.unlink(missing_ok=True)
            except OSError:
                pass


def format_docx_passport(info: dict[str, Any]) -> str:
    """Компактная текстовая сводка «Паспорт документа» для контекста модели."""
    page = (info.get("pageSetup") or {}).get("primary") or {}
    margins = page.get("marginsMm") or {}
    footer = page.get("footer") or {}
    styles = info.get("styles") or {}
    structure = info.get("structure") or {}
    pages = info.get("pages") or {}

    size = page.get("pageSizeMm") or {}
    orientation = "альбомная" if page.get("orientation") == "landscape" else "книжная"
    lines = [
        "Паспорт документа (структурный анализ .docx):",
        (
            f"Страница: {size.get('width')}×{size.get('height')} мм ({orientation}); "
            f"поля: верх {margins.get('top')} / низ {margins.get('bottom')} / "
            f"лево {margins.get('left')} / право {margins.get('right')} мм; "
            f"колонтитул: {'есть' if footer.get('hasFooter') else 'нет'}"
            f"{', номер страницы (PAGE): ' + ('да' if footer.get('hasPageNumber') else 'нет') if footer.get('hasFooter') or footer.get('hasPageNumber') else ''}"
        ),
        (
            f"Шрифт: {styles.get('fontName')} {styles.get('sizePt')} pt, "
            f"интервал {styles.get('lineSpacing')}, "
            f"отступ 1-й строки {styles.get('firstLineIndentCm')} см, "
            f"выравнивание: {styles.get('alignmentLabel')}"
        ),
    ]

    image_cards: list[str] = []
    for image in (structure.get("images") or [])[:4]:
        name = Path(str(image.get("archive") or "?")).name
        pixels = image.get("pixels")
        parts = [name]
        if pixels:
            parts.append(f"{pixels[0]}×{pixels[1]} px")
        if image.get("displayCm"):
            parts.append(f"в документе {image['displayCm'][0]}×{image['displayCm'][1]} см")
        if image.get("caption"):
            parts.append(f"подпись: {image['caption'][:60]}")
        image_cards.append("(" + ", ".join(parts) + ")")
    more = len(structure.get("images") or []) - len(image_cards)
    tail = f" …и ещё {more}" if more > 0 else ""
    lines.append(
        f"Структура: заголовков: {structure.get('headingCount')}, "
        f"таблиц: {structure.get('tableCount')}, "
        f"картинок: {len(structure.get('images') or [])} {' '.join(image_cards)}{tail}".rstrip()
    )

    if pages:
        if pages.get("estimated"):
            lines.append(
                f"Страниц (оценка): ~{pages.get('pages')} "
                f"(≈{pages.get('charsPerPage')} зн./стр., estimated: true)"
            )
        else:
            lines.append(
                f"Страниц (точно, {pages.get('method')}): {pages.get('pages')}"
            )
    return "\n".join(lines)
