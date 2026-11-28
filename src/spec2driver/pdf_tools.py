"""PyMuPDF utilities (spec 02 §1).

Every public page number in this module is **1-indexed** (matching PDF viewers and the `source_page`
citations in the IR). PyMuPDF is 0-indexed internally; conversion happens only at this boundary.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pymupdf

IngestMode = Literal["png", "pdf"]
INGEST_MODES: frozenset[str] = frozenset({"png", "pdf"})

MIN_DPI = 36
MAX_DPI = 600
HEX_BYTE_RE = re.compile(r"0x[0-9A-Fa-f]{2}")


@dataclass(frozen=True)
class PdfInfo:
    path: Path
    page_count: int
    file_size_bytes: int
    sha256: str
    has_extractable_text: bool


def _open(pdf_path: Path) -> pymupdf.Document:
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path}")
    return pymupdf.open(path)


def _check_page(page_1idx: int, page_count: int) -> None:
    if isinstance(page_1idx, bool) or not isinstance(page_1idx, int):
        raise ValueError(f"page numbers must be ints, got {page_1idx!r}")
    if not 1 <= page_1idx <= page_count:
        raise ValueError(f"page {page_1idx} out of range 1..{page_count}")


def validate_pages(pages_1idx: Sequence[int], page_count: int) -> list[int]:
    """Validate a non-empty, duplicate-free list of 1-indexed pages; returns it (order preserved)."""
    pages = list(pages_1idx)
    if not pages:
        raise ValueError("page list must not be empty")
    for p in pages:
        _check_page(p, page_count)
    if len(set(pages)) != len(pages):
        raise ValueError(f"duplicate page numbers in {pages}")
    return pages


def _check_dpi(dpi: int) -> None:
    if isinstance(dpi, bool) or not isinstance(dpi, int) or not MIN_DPI <= dpi <= MAX_DPI:
        raise ValueError(f"dpi must be an int in {MIN_DPI}..{MAX_DPI}, got {dpi!r}")


def get_pdf_info(pdf_path: Path) -> PdfInfo:
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path}")
    data = path.read_bytes()
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page_count = doc.page_count
        has_text = any(page.get_text("text").strip() for page in doc)
    return PdfInfo(
        path=path,
        page_count=page_count,
        file_size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        has_extractable_text=has_text,
    )


def slice_pdf_bytes(pdf_path: Path, pages_1idx: Sequence[int]) -> bytes:
    """Return an in-memory sub-PDF holding exactly `pages_1idx`, in the given order."""
    with _open(pdf_path) as src:
        pages = validate_pages(pages_1idx, src.page_count)
        with pymupdf.open() as out:
            for p in pages:
                out.insert_pdf(src, from_page=p - 1, to_page=p - 1)
            return out.tobytes(garbage=3, deflate=True)


def _pixmap_png(page: pymupdf.Page, *, dpi: int, grayscale: bool, clip: pymupdf.Rect | None) -> bytes:
    colorspace = pymupdf.csGRAY if grayscale else pymupdf.csRGB
    pix = page.get_pixmap(dpi=dpi, colorspace=colorspace, alpha=False, clip=clip)
    return pix.tobytes("png")


def render_page_png_bytes(pdf_path: Path, page_1idx: int, dpi: int = 150, grayscale: bool = True) -> bytes:
    _check_dpi(dpi)
    with _open(pdf_path) as doc:
        _check_page(page_1idx, doc.page_count)
        return _pixmap_png(doc[page_1idx - 1], dpi=dpi, grayscale=grayscale, clip=None)


def crop_page_png_bytes(
    pdf_path: Path,
    page_1idx: int,
    rect: tuple[float, float, float, float] | None = None,
    dpi: int = 200,
    grayscale: bool = True,
) -> bytes:
    """Render a page (or a clip `rect=(x0, y0, x1, y1)` in PDF points) to PNG; used by Stage 4 repairs."""
    _check_dpi(dpi)
    with _open(pdf_path) as doc:
        _check_page(page_1idx, doc.page_count)
        page = doc[page_1idx - 1]
        clip = None
        if rect is not None:
            clip = pymupdf.Rect(*rect) & page.rect
            if clip.is_empty or clip.width < 1 or clip.height < 1:
                raise ValueError(f"crop rect {rect} does not intersect page {page_1idx} ({tuple(page.rect)})")
        return _pixmap_png(page, dpi=dpi, grayscale=grayscale, clip=clip)


def extract_page_text(pdf_path: Path, page_1idx: int) -> str:
    with _open(pdf_path) as doc:
        _check_page(page_1idx, doc.page_count)
        return doc[page_1idx - 1].get_text("text")


def find_hex_pages(pdf_path: Path) -> list[int]:
    """Fallback heuristic (spec 02 §3.6): 1-indexed pages whose text contains `0x[0-9A-Fa-f]{2}`."""
    with _open(pdf_path) as doc:
        return [i + 1 for i, page in enumerate(doc) if HEX_BYTE_RE.search(page.get_text("text"))]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def build_page_media_blocks(
    pdf_path: Path, pages_1idx: Sequence[int], mode: str, dpi: int = 150
) -> list[dict[str, Any]]:
    """Single modality adapter returning Responses-API user content blocks for the given pages.

    * ``png``: for each page an ``input_text`` label ``"Page N:"`` followed by its ``input_image``.
    * ``pdf``: one ``input_text`` block listing the original page numbers in slice order, followed by a
      single ``input_file`` sub-PDF containing exactly those pages.
    """
    if mode not in INGEST_MODES:
        raise ValueError(f"mode must be one of {sorted(INGEST_MODES)}, got {mode!r}")
    if mode == "png":
        _check_dpi(dpi)
        blocks: list[dict[str, Any]] = []
        with _open(pdf_path) as doc:
            for p in validate_pages(pages_1idx, doc.page_count):
                png = _pixmap_png(doc[p - 1], dpi=dpi, grayscale=True, clip=None)
                blocks.append({"type": "input_text", "text": f"Page {p}:"})
                blocks.append({"type": "input_image", "image_url": f"data:image/png;base64,{_b64(png)}"})
        return blocks
    with _open(pdf_path) as doc:
        pages = validate_pages(pages_1idx, doc.page_count)
    mapping = ", ".join(f"slice page {i} = Page {p}" for i, p in enumerate(pages, start=1))
    label = (
        f"The attached PDF slice contains {len(pages)} page(s) of the original datasheet, in this order: "
        f"{mapping}. Cite the original Page numbers ({', '.join(str(p) for p in pages)}) as source_page."
    )
    pdf_bytes = slice_pdf_bytes(pdf_path, pages)
    return [
        {"type": "input_text", "text": label},
        {
            "type": "input_file",
            "filename": "slice.pdf",
            "file_data": f"data:application/pdf;base64,{_b64(pdf_bytes)}",
        },
    ]
