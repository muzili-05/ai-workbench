"""Tests for Stage 2 dual-track document parsing, chunking, blob safety, and bilingual tokenizer."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from workbench.documents.blob_store import LocalFileBlobStore
from workbench.documents.chunking import ChunkingConfig, chunk_parsed_document
from workbench.documents.parser import parse_document_bytes
from workbench.documents.tokenizer import build_fts5_match_query, tokenize_for_bm25
from workbench.errors import AppError


async def test_markdown_track_preserves_headings_and_ignores_code_fences() -> None:
    md_content = b"""# Service Runbook

Overview of service architecture.

## Memory OOM Mitigation

```bash
# This comment inside a code fence MUST NOT become a heading!
kubectl get pods --all-namespaces
```

Restart pods cleanly after capturing a heap dump.

### Postmortem Checklist

Verify memory limits and alert rules.
"""

    parsed = await parse_document_bytes(
        filename="runbook.md",
        raw_bytes=md_content,
        mime_type="text/markdown",
    )
    assert parsed.format == "markdown"
    assert parsed.parser_track == "structured_text"
    heading_paths = [sec.heading_path for sec in parsed.sections]
    assert ("Service Runbook",) in heading_paths
    assert ("Service Runbook", "Memory OOM Mitigation") in heading_paths
    assert ("Service Runbook", "Memory OOM Mitigation", "Postmortem Checklist") in heading_paths
    # Ensure the bash comment was NOT turned into a heading.
    assert all("This comment" not in " / ".join(hp) for hp in heading_paths)

    drafts = chunk_parsed_document(
        parsed,
        ChunkingConfig(strategy="heading-aware", max_characters=500, overlap_characters=50),
    )
    assert len(drafts) >= 3
    assert any(
        d.heading_path == ("Service Runbook", "Memory OOM Mitigation")
        and "kubectl get pods" in d.content
        for d in drafts
    )


async def test_pdf_rich_layout_two_column_reading_order_and_headings() -> None:
    import pymupdf

    doc: Any = pymupdf.open()
    page: Any = doc.new_page(width=600, height=800)
    # Full-width banner heading
    page.insert_text((50, 50), "Candidate Resume Profile", fontsize=18)
    # Left column (x < 300)
    page.insert_text((40, 120), "LEFT_TOP_EXPERIENCE Senior Backend Engineer", fontsize=11)
    page.insert_text((40, 180), "LEFT_BOTTOM_SKILLS Python FastAPI SQLite", fontsize=11)
    # Right column (x > 300)
    page.insert_text((340, 120), "RIGHT_TOP_EDUCATION MSc Computer Science", fontsize=11)
    page.insert_text((340, 180), "RIGHT_BOTTOM_AWARDS Distributed Systems Award", fontsize=11)
    pdf_bytes: bytes = doc.tobytes()
    doc.close()

    parsed = await parse_document_bytes(
        filename="resume.pdf",
        raw_bytes=pdf_bytes,
        mime_type="application/pdf",
    )
    assert parsed.format == "pdf"
    assert parsed.parser_track == "rich_layout"
    assert parsed.parser_name == "pymupdf_layout"
    assert parsed.page_count == 1
    assert "Candidate Resume Profile" in parsed.text

    # Reading order must traverse top banner -> entire left column -> entire right column.
    idx_header = parsed.text.index("Candidate Resume Profile")
    idx_left_top = parsed.text.index("LEFT_TOP_EXPERIENCE")
    idx_left_bottom = parsed.text.index("LEFT_BOTTOM_SKILLS")
    idx_right_top = parsed.text.index("RIGHT_TOP_EDUCATION")
    idx_right_bottom = parsed.text.index("RIGHT_BOTTOM_AWARDS")
    assert idx_header < idx_left_top < idx_left_bottom < idx_right_top < idx_right_bottom
    assert all(sec.page_number == 1 for sec in parsed.sections)


async def test_pdf_blank_page_rejected_with_actionable_error() -> None:
    import pymupdf

    doc: Any = pymupdf.open()
    doc.new_page(width=400, height=400)
    blank_pdf: bytes = doc.tobytes()
    doc.close()

    with pytest.raises(AppError) as exc_info:
        await parse_document_bytes(filename="scanned.pdf", raw_bytes=blank_pdf)
    assert exc_info.value.code == "VALIDATION_INVALID_ARGUMENT"


async def test_docx_preserves_document_order_with_interleaved_tables() -> None:
    from docx import Document as DocxDocument

    docx_doc = DocxDocument()
    docx_doc.add_heading("Incident Architecture", level=1)
    docx_doc.add_paragraph("BEFORE_TABLE_TEXT explains service topology.")
    table = docx_doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Service"
    table.cell(0, 1).text = "SLO"
    table.cell(1, 0).text = "payments-api"
    table.cell(1, 1).text = "99.95%"
    docx_doc.add_heading("Mitigation Steps", level=2)
    docx_doc.add_paragraph("AFTER_TABLE_TEXT triggers circuit breaker.")

    buf = BytesIO()
    docx_doc.save(buf)
    raw_docx = buf.getvalue()

    parsed = await parse_document_bytes(
        filename="architecture.docx",
        raw_bytes=raw_docx,
    )
    assert parsed.format == "docx"
    assert parsed.parser_track == "rich_layout"
    assert parsed.parser_name == "python_docx"
    assert "| Service | SLO |" in parsed.text
    assert "| payments-api | 99.95% |" in parsed.text
    assert (
        parsed.text.index("BEFORE_TABLE_TEXT")
        < parsed.text.index("| payments-api | 99.95% |")
        < parsed.text.index("AFTER_TABLE_TEXT")
    )
    assert any(
        sec.heading_path == ("Incident Architecture", "Mitigation Steps")
        for sec in parsed.sections
    )


async def test_chunking_strategies_fixed_and_paragraph() -> None:
    paragraphs = "\n\n".join(
        f"Paragraph {idx}: " + ("redis cluster latency spike troubleshooting " * 8)
        for idx in range(6)
    )
    parsed = await parse_document_bytes(
        filename="notes.txt",
        raw_bytes=paragraphs.encode("utf-8"),
        mime_type="text/plain",
    )

    fixed_chunks = chunk_parsed_document(
        parsed,
        ChunkingConfig(strategy="fixed-character", max_characters=400, overlap_characters=80),
    )
    assert len(fixed_chunks) >= 4
    assert all(len(c.content) <= 450 for c in fixed_chunks)

    para_chunks = chunk_parsed_document(
        parsed,
        ChunkingConfig(strategy="paragraph", max_characters=500, overlap_characters=0),
    )
    assert len(para_chunks) >= 3
    assert all(c.char_end >= c.char_start for c in para_chunks)


async def test_blob_store_atomic_io_and_path_traversal_guard(tmp_path: Path) -> None:
    store = LocalFileBlobStore(tmp_path / "blobs")
    saved = await store.put_bytes("usr_1/doc_1/raw.md", b"hello blob")
    assert saved == "usr_1/doc_1/raw.md"
    assert await store.exists(saved) is True
    assert await store.get_bytes(saved) == b"hello blob"

    await store.delete(saved)
    assert await store.exists(saved) is False
    assert await store.get_bytes(saved) is None

    for unsafe in ("../escape.txt", "a/../../escape.txt", "/etc/passwd", "bad\x00name"):
        with pytest.raises(AppError) as exc_info:
            await store.put_bytes(unsafe, b"nope")
        assert exc_info.value.code == "VALIDATION_INVALID_ARGUMENT"


def test_bilingual_tokenizer_and_safe_fts5_query_builder() -> None:
    tokens = tokenize_for_bm25("数据库连接超时 ERR_OOM_KILLED pod-01", heading_path="故障排查")
    assert "数据" in tokens
    assert "连接" in tokens
    assert "超时" in tokens
    assert "err_oom_killed" in tokens
    assert "oom" in tokens
    assert "pod-01" in tokens

    # Malicious / FTS5-operator-heavy user query must be safely quoted.
    fts_query = build_fts5_match_query('数据库连接 NOT "foo":bar* NEAR/2 (OOM)')
    assert '"数据"' in fts_query
    assert '"oom"' in fts_query
    assert 'NOT "' not in fts_query
