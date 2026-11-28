# Spec 02 — PDF Ingest, Modality Probe & Stage 1 Triage

## 1. PDF Utilities (`src/spec2driver/pdf_tools.py`)
Use `pymupdf` (`import fitz`). All page numbers in the codebase and schemas are **1-indexed** to match PDF viewers and datasheet citations (`fitz` uses 0-indexed internally—convert cleanly at the boundary).

Required functions:
- `get_pdf_info(pdf_path: Path) -> PdfInfo`: returns `page_count`, `file_size_bytes`, `sha256`, and `has_extractable_text`.
- `slice_pdf_bytes(pdf_path: Path, pages_1idx: list[int]) -> bytes`: creates an in-memory sub-PDF containing only the specified 1-indexed pages.
- `render_page_png_bytes(pdf_path: Path, page_1idx: int, dpi: int = 150, grayscale: bool = True) -> bytes`: renders a crisp grayscale PNG (grayscale cuts base64 payload size ~50–65% while keeping register tables and bitfield diagrams razor-sharp).
- `extract_page_text(pdf_path: Path, page_1idx: int) -> str`: extracts raw text for lightweight local heuristics/debugging (never used as sole source for Stage 2 because bitfield tables/diagrams lose column alignment in plain text).

---

## 2. Day 1 Modality Probe (`spec2driver smoke --chip bme280`)
Meta's docs list native `PDF` and `image` input for `muse-ember-1.0`. Before committing the full corpus, run a 2-call diagnostic probe on a 4-page register-map slice of `BME280.pdf`:
1. **Probe A (`pdf` mode):** Send sliced sub-PDF as base64 `input_file` (`{"type": "input_file", "filename": "slice.pdf", "file_data": "data:application/pdf;base64,..."}`).
2. **Probe B (`png` mode):** Send the same 4 pages rendered at 150-DPI grayscale `input_image` (`{"type": "input_image", "image_url": "data:image/png;base64,..."}`).

Compare:
- Did the API accept the payload without HTTP 400?
- Exact `input_tokens` per page (from `/v1/responses/input_tokens`).
- Extraction accuracy on `BME280` registers (`id = 0xD0`, `reset = 0xE0`, `ctrl_hum = 0xF2`, `status = 0xF3`, `ctrl_meas = 0xF4`, `config = 0xF5`).

Lock the winner in `.env` as `SPEC2DRIVER_INGEST_MODE=pdf` or `SPEC2DRIVER_INGEST_MODE=png`. `pdf_tools.py` and `prompts.py` MUST support both modes cleanly via a single adapter function `build_page_media_blocks(pdf_path, pages_1idx, mode, dpi)`.

---

## 3. Stage 1 — Page Triage (`src/spec2driver/triage.py`)
### Purpose
A typical 50–120 page IC datasheet has 65–80% non-register pages (cover, ordering codes, electrical characteristic graphs, mechanical package drawings, tape-and-reel specs, legal disclaimers). Stage 1 drops those pages at `minimal` reasoning effort so Stage 2 never pays to extract them.

### Algorithm
1. Read `page_count` from `pdf_tools.get_pdf_info()`.
2. Partition pages `1..page_count` into windows of `WINDOW_SIZE = 12` pages (e.g., `1..12`, `13..24`, ...).
   - For Stage 1 triage in `png` mode, render at **100 DPI grayscale** (plenty legible to identify register tables vs mechanical drawings while minimizing input tokens).
   - If `EmberClient` raises `ContextBudgetError`, automatically halve the window size and retry.
3. Dispatch windows concurrently under the pipeline semaphore with:
   - `reasoning.effort = "minimal"`
   - `max_output_tokens = 4096`
   - Static cached triage developer prefix (from `prompts.py`)
   - Output validated against `schemas/triage_result.schema.json`
4. Classify each page with one or more tags:
   - `register_map`: summary table of register addresses/names/reset values
   - `bitfield_detail`: per-register bit breakdown tables/diagrams
   - `bus_protocol`: I2C slave addresses, SPI read/write bit, byte order, multi-byte addressing
   - `init_sequence`: power-on setup, chip ID check, operating mode config
   - `irrelevant`: everything else
5. **Keep rule:** Keep any page where `tags` contains anything other than `irrelevant`, PLUS a 1-page safety margin only if a `register_map` or `bitfield_detail` page ends mid-table (optional heuristic: keep page `p` if tagged relevant).
6. **Fallback safety:** If Stage 1 keeps `0` pages (e.g., unusual datasheet formatting), fall back to keeping pages containing hex patterns `0x[0-9A-Fa-f]{2}` via `extract_page_text` and log a warning.
7. Save merged checkpoint atomically to `work/<chip_id>/triage.json`.
