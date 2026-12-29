"""Dual-track document parser: structured text (Markdown/TXT) and rich layout (PDF/DOCX)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from statistics import median
from typing import Any, Literal, cast

from workbench.errors import AppError

DocumentFormat = Literal["markdown", "text", "pdf", "docx"]
ParserTrack = Literal["structured_text", "rich_layout"]

EXTENSION_TO_FORMAT: dict[str, DocumentFormat] = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".txt": "text",
    ".pdf": "pdf",
    ".docx": "docx",
}

ALLOWED_MIME_BY_FORMAT: dict[DocumentFormat, frozenset[str]] = {
    "markdown": frozenset(
        {"", "application/octet-stream", "text/markdown", "text/x-markdown", "text/plain"}
    ),
    "text": frozenset({"", "application/octet-stream", "text/plain"}),
    "pdf": frozenset({"", "application/octet-stream", "application/pdf"}),
    "docx": frozenset(
        {
            "",
            "application/octet-stream",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/zip",
        }
    ),
}

CANONICAL_MIME_BY_FORMAT: dict[DocumentFormat, str] = {
    "markdown": "text/markdown",
    "text": "text/plain",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


@dataclass(frozen=True, slots=True)
class ParsedSection:
    heading_path: tuple[str, ...]
    text: str
    page_number: int | None
    section_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "headingPath": list(self.heading_path),
            "text": self.text,
            "pageNumber": self.page_number,
            "sectionIndex": self.section_index,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, fallback_index: int = 0) -> ParsedSection:
        raw_path = raw.get("headingPath", [])
        heading_path = (
            tuple(str(part).strip() for part in cast(list[Any], raw_path) if str(part).strip())
            if isinstance(raw_path, list)
            else ()
        )
        raw_page = raw.get("pageNumber")
        page_number = (
            raw_page
            if isinstance(raw_page, int) and not isinstance(raw_page, bool)
            else None
        )
        raw_idx = raw.get("sectionIndex")
        section_index = (
            raw_idx
            if isinstance(raw_idx, int) and not isinstance(raw_idx, bool)
            else fallback_index
        )
        return cls(
            heading_path=heading_path,
            text=str(raw.get("text", "")),
            page_number=page_number,
            section_index=section_index,
        )


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    format: DocumentFormat
    parser_track: ParserTrack
    parser_name: str
    text: str
    sections: tuple[ParsedSection, ...]
    page_count: int | None
    warnings: tuple[str, ...] = ()


def detect_document_format(filename: str, mime_type: str | None) -> tuple[DocumentFormat, str]:
    """Validate file extension and MIME type and return (format, canonical_mime)."""
    suffix = Path(filename).suffix.lower()
    doc_format = EXTENSION_TO_FORMAT.get(suffix)
    if doc_format is None:
        supported = ", ".join(sorted(EXTENSION_TO_FORMAT.keys()))
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Unsupported file extension '{suffix or '(none)'}'. Supported: {supported}.",
        )
    normalized_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if normalized_mime not in ALLOWED_MIME_BY_FORMAT[doc_format]:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"MIME type '{normalized_mime}' is not allowed for '{doc_format}' documents.",
        )
    canonical_mime = (
        normalized_mime
        if normalized_mime and normalized_mime != "application/octet-stream"
        else CANONICAL_MIME_BY_FORMAT[doc_format]
    )
    return doc_format, canonical_mime


async def parse_document_bytes(
    *,
    filename: str,
    raw_bytes: bytes,
    mime_type: str | None = None,
) -> ParsedDocument:
    """Parse uploaded document bytes via Track A (structured text) or Track B (rich layout)."""
    if not raw_bytes:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "Uploaded file must not be empty.")
    doc_format, _ = detect_document_format(filename, mime_type)

    if doc_format == "markdown":
        return _parse_markdown(raw_bytes)
    if doc_format == "text":
        return _parse_plain_text(raw_bytes)
    if doc_format == "pdf":
        return await asyncio.to_thread(_parse_pdf_layout, raw_bytes)
    return await asyncio.to_thread(_parse_docx_structured, raw_bytes)


def _decode_utf8_text(raw_bytes: bytes) -> str:
    try:
        decoded = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "Text/Markdown document must be valid UTF-8.",
        ) from exc
    normalized = decoded.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "Document contains no extractable text.")
    return normalized


def _parse_markdown(raw_bytes: bytes) -> ParsedDocument:
    text = _decode_utf8_text(raw_bytes)
    sections = _split_markdown_sections(text, page_number=None)
    return ParsedDocument(
        format="markdown",
        parser_track="structured_text",
        parser_name="markdown_ast",
        text=text,
        sections=tuple(sections),
        page_count=None,
    )


def _parse_plain_text(raw_bytes: bytes) -> ParsedDocument:
    text = _decode_utf8_text(raw_bytes)
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    sections = [
        ParsedSection(heading_path=(), text=para, page_number=None, section_index=idx)
        for idx, para in enumerate(paragraphs)
    ]
    return ParsedDocument(
        format="text",
        parser_track="structured_text",
        parser_name="plain_text",
        text=text,
        sections=tuple(sections),
        page_count=None,
    )


def _split_markdown_sections(text: str, *, page_number: int | None) -> list[ParsedSection]:
    """Split Markdown by ATX headings while ignoring '#' lines inside fenced code blocks."""
    lines = text.split("\n")
    sections: list[ParsedSection] = []
    heading_stack: list[tuple[int, str]] = []
    current_lines: list[str] = []
    current_heading_path: tuple[str, ...] = ()
    in_fence = False
    fence_char = ""
    fence_len = 0

    def flush() -> None:
        block = "\n".join(current_lines).strip()
        if block:
            sections.append(
                ParsedSection(
                    heading_path=current_heading_path,
                    text=block,
                    page_number=page_number,
                    section_index=len(sections),
                )
            )

    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence_match is not None:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
            current_lines.append(line)
            continue

        if not in_fence:
            heading_match = _ATX_HEADING_RE.match(line)
            if heading_match is not None:
                flush()
                current_lines = [line]
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                if title:
                    heading_stack.append((level, title))
                current_heading_path = tuple(item[1] for item in heading_stack)
                continue

        current_lines.append(line)

    flush()
    if not sections and text.strip():
        sections.append(
            ParsedSection(
                heading_path=(),
                text=text.strip(),
                page_number=page_number,
                section_index=0,
            )
        )
    return sections


@dataclass(frozen=True, slots=True)
class _LayoutBlock:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    max_font_size: float
    is_table: bool = False


def _parse_pdf_layout(raw_bytes: bytes) -> ParsedDocument:
    """Layout-aware PDF extraction using PyMuPDF with two-column ordering and pypdf fallback."""
    warnings: list[str] = []
    try:
        return _parse_pdf_with_pymupdf(raw_bytes, warnings=warnings)
    except AppError:
        raise
    except Exception as exc:
        warnings.append(f"PyMuPDF layout parser fell back to pypdf ({exc.__class__.__name__}).")
        return _parse_pdf_with_pypdf(raw_bytes, warnings=warnings)


def _parse_pdf_with_pymupdf(raw_bytes: bytes, *, warnings: list[str]) -> ParsedDocument:
    import pymupdf

    doc: Any = pymupdf.open(stream=raw_bytes, filetype="pdf")
    try:
        page_count = int(len(doc))
        if page_count == 0:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "PDF document has zero pages.")

        # Collect blocks and font-size statistics across pages to infer heading thresholds.
        per_page_blocks: list[tuple[int, float, list[_LayoutBlock]]] = []
        all_font_sizes: list[float] = []

        for page_idx in range(page_count):
            page: Any = doc[page_idx]
            page_width = float(page.rect.width) if page.rect is not None else 600.0
            blocks, font_sizes = _extract_pymupdf_page_blocks(page)
            all_font_sizes.extend(font_sizes)
            ordered = _order_layout_blocks(blocks, page_width=page_width)
            per_page_blocks.append((page_idx + 1, page_width, ordered))

        body_font_size = median(all_font_sizes) if all_font_sizes else 11.0
        heading_threshold = body_font_size * 1.22

        sections: list[ParsedSection] = []
        rendered_pages: list[str] = []
        current_heading: tuple[str, ...] = ()

        for page_num, _width, ordered_blocks in per_page_blocks:
            page_parts: list[str] = []
            current_buffer: list[str] = []

            for blk in ordered_blocks:
                cleaned = blk.text.strip()
                if not cleaned:
                    continue
                is_heading = (
                    not blk.is_table
                    and blk.max_font_size >= heading_threshold
                    and "\n" not in cleaned
                    and 2 <= len(cleaned) <= 120
                )
                if is_heading:
                    _append_pdf_section(
                        sections,
                        buffer=current_buffer,
                        heading_path=current_heading,
                        page_number=page_num,
                    )
                    current_buffer = [f"## {cleaned}"]
                    current_heading = (cleaned,)
                    page_parts.append(f"## {cleaned}")
                else:
                    current_buffer.append(cleaned)
                    page_parts.append(cleaned)

            _append_pdf_section(
                sections,
                buffer=current_buffer,
                heading_path=current_heading,
                page_number=page_num,
            )
            if page_parts:
                rendered_pages.append("\n\n".join(page_parts))

        full_text = "\n\n".join(rendered_pages).strip()
        if not full_text:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "No extractable text found in PDF (scanned or image-only PDFs require OCR).",
            )

        return ParsedDocument(
            format="pdf",
            parser_track="rich_layout",
            parser_name="pymupdf_layout",
            text=full_text,
            sections=tuple(sections),
            page_count=page_count,
            warnings=tuple(warnings),
        )
    finally:
        doc.close()


def _append_pdf_section(
    sections: list[ParsedSection],
    *,
    buffer: list[str],
    heading_path: tuple[str, ...],
    page_number: int,
) -> None:
    body = "\n\n".join(buffer).strip()
    if body:
        sections.append(
            ParsedSection(
                heading_path=heading_path,
                text=body,
                page_number=page_number,
                section_index=len(sections),
            )
        )


def _extract_pymupdf_page_blocks(page: Any) -> tuple[list[_LayoutBlock], list[float]]:
    blocks: list[_LayoutBlock] = []
    font_sizes: list[float] = []
    table_bboxes: list[tuple[float, float, float, float]] = []

    # Extract tables if PyMuPDF table finder is available on this page.
    find_tables = getattr(page, "find_tables", None)
    if callable(find_tables):
        try:
            table_finder: Any = find_tables()
            raw_tables: list[Any] = list(getattr(table_finder, "tables", None) or [])
            for table in raw_tables:
                table_any: Any = table
                rows: Any = table_any.extract()
                md_table = _format_markdown_table(cast(Sequence[Sequence[str | None]], rows))
                if md_table:
                    raw_bbox: Sequence[Any] = cast(Sequence[Any], table_any.bbox)
                    bbox = tuple(float(coord) for coord in raw_bbox)
                    if len(bbox) == 4:
                        table_bboxes.append((bbox[0], bbox[1], bbox[2], bbox[3]))
                        blocks.append(
                            _LayoutBlock(
                                x0=bbox[0],
                                y0=bbox[1],
                                x1=bbox[2],
                                y1=bbox[3],
                                text=md_table,
                                max_font_size=0.0,
                                is_table=True,
                            )
                        )
        except Exception:
            # Table extraction is best-effort; fall through to text blocks.
            pass

    page_dict: dict[str, Any] = cast(dict[str, Any], page.get_text("dict"))
    for raw_block in page_dict.get("blocks", []):
        if raw_block.get("type") != 0:
            continue
        bbox = raw_block.get("bbox", (0.0, 0.0, 0.0, 0.0))
        x0, y0, x1, y1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
        if _overlaps_any_bbox((x0, y0, x1, y1), table_bboxes):
            continue

        line_texts: list[str] = []
        block_max_font = 0.0
        for line in raw_block.get("lines", []):
            span_texts: list[str] = []
            for span in line.get("spans", []):
                span_text = str(span.get("text", ""))
                if span_text.strip():
                    size = float(span.get("size", 0.0))
                    if size > 0.0:
                        font_sizes.append(size)
                        block_max_font = max(block_max_font, size)
                span_texts.append(span_text)
            joined_line = "".join(span_texts).strip()
            if joined_line:
                line_texts.append(joined_line)

        block_text = "\n".join(line_texts).strip()
        if block_text:
            blocks.append(
                _LayoutBlock(
                    x0=x0,
                    y0=y0,
                    x1=x1,
                    y1=y1,
                    text=block_text,
                    max_font_size=block_max_font,
                )
            )
    return blocks, font_sizes


def _order_layout_blocks(
    blocks: Sequence[_LayoutBlock],
    *,
    page_width: float,
) -> list[_LayoutBlock]:
    """Order blocks naturally, detecting two-column layouts (e.g. resumes and papers)."""
    if len(blocks) <= 1 or page_width <= 0:
        return list(blocks)

    midpoint = page_width / 2.0
    gutter_tol = page_width * 0.04
    left_blocks: list[_LayoutBlock] = []
    right_blocks: list[_LayoutBlock] = []
    spanning_blocks: list[_LayoutBlock] = []

    for blk in blocks:
        if blk.x1 <= midpoint + gutter_tol:
            left_blocks.append(blk)
        elif blk.x0 >= midpoint - gutter_tol:
            right_blocks.append(blk)
        else:
            spanning_blocks.append(blk)

    # Treat as two-column only when both sides have meaningful stacked content.
    is_two_column = len(left_blocks) >= 2 and len(right_blocks) >= 2
    if not is_two_column:
        return sorted(blocks, key=lambda b: (round(b.y0, 1), round(b.x0, 1)))

    col_top = min(b.y0 for b in (*left_blocks, *right_blocks))
    col_bottom = max(b.y1 for b in (*left_blocks, *right_blocks))
    top_spanning = sorted(
        [b for b in spanning_blocks if b.y1 <= col_top + 10.0],
        key=lambda b: (round(b.y0, 1), round(b.x0, 1)),
    )
    bottom_spanning = sorted(
        [b for b in spanning_blocks if b.y0 >= col_bottom - 10.0 and b not in top_spanning],
        key=lambda b: (round(b.y0, 1), round(b.x0, 1)),
    )
    mid_spanning = sorted(
        [b for b in spanning_blocks if b not in top_spanning and b not in bottom_spanning],
        key=lambda b: (round(b.y0, 1), round(b.x0, 1)),
    )
    left_sorted = sorted(left_blocks, key=lambda b: (round(b.y0, 1), round(b.x0, 1)))
    right_sorted = sorted(right_blocks, key=lambda b: (round(b.y0, 1), round(b.x0, 1)))
    return [*top_spanning, *left_sorted, *right_sorted, *mid_spanning, *bottom_spanning]


def _overlaps_any_bbox(
    bbox: tuple[float, float, float, float],
    targets: Sequence[tuple[float, float, float, float]],
) -> bool:
    x0, y0, x1, y1 = bbox
    area = max((x1 - x0) * (y1 - y0), 1e-6)
    for tx0, ty0, tx1, ty1 in targets:
        ix0 = max(x0, tx0)
        iy0 = max(y0, ty0)
        ix1 = min(x1, tx1)
        iy1 = min(y1, ty1)
        if ix1 > ix0 and iy1 > iy0:
            inter = (ix1 - ix0) * (iy1 - iy0)
            if inter / area >= 0.5:
                return True
    return False


def _parse_pdf_with_pypdf(raw_bytes: bytes, *, warnings: list[str]) -> ParsedDocument:
    from pypdf import PdfReader

    try:
        reader = PdfReader(BytesIO(raw_bytes))
    except Exception as exc:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Failed to read PDF document: {exc.__class__.__name__}.",
        ) from exc

    sections: list[ParsedSection] = []
    page_texts: list[str] = []
    for idx, page in enumerate(reader.pages):
        try:
            extracted = (page.extract_text() or "").replace("\r\n", "\n").strip()
        except Exception:
            extracted = ""
        if extracted:
            page_texts.append(extracted)
            sections.append(
                ParsedSection(
                    heading_path=(),
                    text=extracted,
                    page_number=idx + 1,
                    section_index=len(sections),
                )
            )

    full_text = "\n\n".join(page_texts).strip()
    if not full_text:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "No extractable text found in PDF (scanned or image-only PDFs require OCR).",
        )
    return ParsedDocument(
        format="pdf",
        parser_track="rich_layout",
        parser_name="pypdf_fallback",
        text=full_text,
        sections=tuple(sections),
        page_count=len(reader.pages),
        warnings=tuple(warnings),
    )


def _parse_docx_structured(raw_bytes: bytes) -> ParsedDocument:
    """Parse .docx preserving headings, list items, and tables in true document order."""
    from docx import Document as DocxDocument
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document: Any = DocxDocument(BytesIO(raw_bytes))
    except Exception as exc:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Failed to read DOCX document: {exc.__class__.__name__}.",
        ) from exc

    body: Any = document.element.body
    if body is None:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "DOCX document has no body content.")

    heading_stack: list[tuple[int, str]] = []
    current_heading_path: tuple[str, ...] = ()
    sections: list[ParsedSection] = []
    current_parts: list[str] = []
    all_parts: list[str] = []

    def flush() -> None:
        joined = "\n\n".join(current_parts).strip()
        if joined:
            sections.append(
                ParsedSection(
                    heading_path=current_heading_path,
                    text=joined,
                    page_number=None,
                    section_index=len(sections),
                )
            )

    for child in body.iterchildren():
        child_any: Any = child
        tag_name = str(child_any.tag).rsplit("}", 1)[-1]
        if tag_name == "p":
            paragraph = Paragraph(child_any, document)
            text = paragraph.text.strip()
            if not text:
                continue
            style_name = (paragraph.style.name if paragraph.style is not None else "") or ""
            heading_level = _docx_heading_level(style_name)
            if heading_level is not None:
                flush()
                while heading_stack and heading_stack[-1][0] >= heading_level:
                    heading_stack.pop()
                heading_stack.append((heading_level, text))
                current_heading_path = tuple(item[1] for item in heading_stack)
                rendered = f"{'#' * heading_level} {text}"
                current_parts = [rendered]
                all_parts.append(rendered)
            else:
                num_pr = child_any.find(
                    ".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}numPr"
                )
                is_list = "list" in style_name.lower() or num_pr is not None
                rendered = f"- {text}" if is_list and not text.startswith(("-", "*")) else text
                current_parts.append(rendered)
                all_parts.append(rendered)
        elif tag_name == "tbl":
            table = Table(child_any, document)
            rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            md_table = _format_markdown_table(rows)
            if md_table:
                current_parts.append(md_table)
                all_parts.append(md_table)

    flush()
    full_text = "\n\n".join(all_parts).strip()
    if not full_text:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "DOCX document contains no extractable text.")

    return ParsedDocument(
        format="docx",
        parser_track="rich_layout",
        parser_name="python_docx",
        text=full_text,
        sections=tuple(sections),
        page_count=None,
    )


def _docx_heading_level(style_name: str) -> int | None:
    lowered = style_name.strip().lower()
    if lowered == "title":
        return 1
    if lowered == "subtitle":
        return 2
    match = re.match(r"^heading\s+([1-6])$", lowered)
    if match is not None:
        return int(match.group(1))
    return None


def _format_markdown_table(rows: Sequence[Sequence[str | None]]) -> str:
    cleaned_rows: list[list[str]] = []
    for row in rows:
        cleaned = [
            re.sub(r"\s+", " ", (cell or "").strip()).replace("|", r"\|")
            for cell in row
        ]
        if any(cleaned):
            cleaned_rows.append(cleaned)
    if not cleaned_rows:
        return ""
    col_count = max(len(r) for r in cleaned_rows)
    padded = [r + [""] * (col_count - len(r)) for r in cleaned_rows]
    header = "| " + " | ".join(padded[0]) + " |"
    separator = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(row) + " |" for row in padded[1:]]
    return "\n".join([header, separator, *body])
