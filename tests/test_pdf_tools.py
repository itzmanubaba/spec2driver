from __future__ import annotations

import base64
import hashlib

import pymupdf
import pytest

from fakes import datasheet_texts, make_pdf
from spec2driver import pdf_tools

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def pdf(tmp_path):
    return make_pdf(tmp_path / "sheet.pdf", datasheet_texts(10))


def _pixmap(png: bytes) -> pymupdf.Pixmap:
    return pymupdf.Pixmap(png)


def _pdf_page_texts(data: bytes) -> list[str]:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return [p.get_text("text") for p in doc]


def test_get_pdf_info(pdf):
    info = pdf_tools.get_pdf_info(pdf)
    data = pdf.read_bytes()
    assert info.page_count == 10
    assert info.file_size_bytes == len(data)
    assert info.sha256 == hashlib.sha256(data).hexdigest()
    assert info.has_extractable_text is True


def test_get_pdf_info_blank_and_missing(tmp_path):
    blank = make_pdf(tmp_path / "blank.pdf", ["", ""])
    assert pdf_tools.get_pdf_info(blank).has_extractable_text is False
    with pytest.raises(FileNotFoundError):
        pdf_tools.get_pdf_info(tmp_path / "nope.pdf")


def test_slice_preserves_requested_order(pdf):
    data = pdf_tools.slice_pdf_bytes(pdf, [7, 5, 2])
    texts = _pdf_page_texts(data)
    assert len(texts) == 3
    assert "I2C interface" in texts[0]
    assert "Register map summary" in texts[1]
    assert "Page body 2." in texts[2]


@pytest.mark.parametrize("pages", [[], [0], [11], [3, 3], [True], ["2"]])
def test_slice_rejects_bad_pages(pdf, pages):
    with pytest.raises(ValueError):
        pdf_tools.slice_pdf_bytes(pdf, pages)


def test_render_png_grayscale_and_dpi(pdf):
    gray150 = pdf_tools.render_page_png_bytes(pdf, 5)
    assert gray150.startswith(PNG_MAGIC)
    pix = _pixmap(gray150)
    assert pix.n == 1  # single gray channel
    assert pix.width == round(612 * 150 / 72)
    rgb = _pixmap(pdf_tools.render_page_png_bytes(pdf, 5, grayscale=False))
    assert rgb.n == 3
    low = _pixmap(pdf_tools.render_page_png_bytes(pdf, 5, dpi=100))
    high = _pixmap(pdf_tools.render_page_png_bytes(pdf, 5, dpi=200))
    assert low.width < pix.width < high.width
    with pytest.raises(ValueError):
        pdf_tools.render_page_png_bytes(pdf, 11)
    with pytest.raises(ValueError):
        pdf_tools.render_page_png_bytes(pdf, 1, dpi=5)


def test_crop_page(pdf):
    full = _pixmap(pdf_tools.crop_page_png_bytes(pdf, 5, dpi=72))
    assert (full.width, full.height) == (612, 792)
    crop = _pixmap(pdf_tools.crop_page_png_bytes(pdf, 5, rect=(0, 0, 306, 200), dpi=72))
    assert (crop.width, crop.height) == (306, 200)
    with pytest.raises(ValueError):
        pdf_tools.crop_page_png_bytes(pdf, 5, rect=(1000, 1000, 1200, 1200))


def test_extract_text_and_hex_pages(pdf):
    assert "0xD0" in pdf_tools.extract_page_text(pdf, 5)
    assert pdf_tools.find_hex_pages(pdf) == [5, 6, 7]


def test_media_blocks_png(pdf):
    blocks = pdf_tools.build_page_media_blocks(pdf, [5, 6], "png", dpi=100)
    assert [b["type"] for b in blocks] == ["input_text", "input_image", "input_text", "input_image"]
    assert blocks[0]["text"] == "Page 5:"
    assert blocks[2]["text"] == "Page 6:"
    prefix = "data:image/png;base64,"
    assert blocks[1]["image_url"].startswith(prefix)
    png = base64.b64decode(blocks[1]["image_url"][len(prefix) :])
    assert png.startswith(PNG_MAGIC)
    assert _pixmap(png).width == round(612 * 100 / 72)
    assert _pixmap(png).n == 1


def test_media_blocks_pdf(pdf):
    blocks = pdf_tools.build_page_media_blocks(pdf, [7, 5], "pdf")
    assert [b["type"] for b in blocks] == ["input_text", "input_file"]
    assert "slice page 1 = Page 7" in blocks[0]["text"]
    assert "slice page 2 = Page 5" in blocks[0]["text"]
    assert blocks[1]["filename"] == "slice.pdf"
    prefix = "data:application/pdf;base64,"
    assert blocks[1]["file_data"].startswith(prefix)
    texts = _pdf_page_texts(base64.b64decode(blocks[1]["file_data"][len(prefix) :]))
    assert len(texts) == 2
    assert "I2C interface" in texts[0]
    assert "Register map summary" in texts[1]


def test_media_blocks_validation(pdf):
    with pytest.raises(ValueError):
        pdf_tools.build_page_media_blocks(pdf, [1], "text")
    with pytest.raises(ValueError):
        pdf_tools.build_page_media_blocks(pdf, [99], "png")
    with pytest.raises(ValueError):
        pdf_tools.build_page_media_blocks(pdf, [], "pdf")
