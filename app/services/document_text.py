"""The words of a Word document, in reading order, for showing it in the app.

Text only: layout, numbering, pictures and text boxes are seen in the Word file itself."""

from __future__ import annotations

import io
from typing import Any

from app.core.errors import ConflictError


def _blocks(container: Any) -> list[dict[str, Any]]:
    from docx.table import Table

    out: list[dict[str, Any]] = []
    for block in container.iter_inner_content():
        if isinstance(block, Table):
            rows = []
            for row in block.rows:
                cells: list[str] = []
                seen: set[Any] = set()
                for cell in row.cells:
                    if cell._tc not in seen:  # a merged cell is listed once
                        seen.add(cell._tc)
                        cells.append(cell.text.strip())
                rows.append(cells)
            out.append({"kind": "table", "text": "", "rows": rows})
        elif block.text.strip():
            out.append({"kind": "text", "text": block.text.strip(), "rows": []})
    return out


def document_blocks(data: bytes) -> list[dict[str, Any]]:
    """Headers, then the body, then footers: [{"kind": "text"|"table", "text", "rows"}]."""
    import docx

    try:
        document = docx.Document(io.BytesIO(data))
        tops: list[dict[str, Any]] = []
        ends: list[dict[str, Any]] = []
        for section in document.sections:
            for found, parts in (
                (tops, (section.first_page_header, section.header)),
                (ends, (section.first_page_footer, section.footer)),
            ):
                for part in parts:
                    if not part.is_linked_to_previous:
                        found.extend(b for b in _blocks(part) if b not in found)
        return [*tops, *_blocks(document), *ends]
    except Exception as exc:
        raise ConflictError(
            "This document cannot be shown here. Download the Word file instead."
        ) from exc
