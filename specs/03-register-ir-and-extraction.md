# Spec 03 — Prompt Caching & Stage 2 Structured IR Extraction

## 1. Prompt Caching Contract (`src/spec2driver/prompts.py`)
Meta Model API automatically caches repeated leading prompt prefixes at **`$0.004 / 1M` tokens** (96% discount off `$0.10 / 1M`).
To guarantee high cache hit rates across 30–40 chips (~80–150 extraction calls):
- `build_extraction_prefix()` MUST return a **byte-identical** `developer` message on EVERY Stage 2 call across EVERY chip.
- **FORBIDDEN in the prefix:** chip name, filename, page numbers, timestamps, run IDs, or dynamic counters.
- **Included in the prefix (aim for ~3,500–6,000 tokens so cache savings compound cleanly):**
  1. Role & extraction rules (strict hex formatting `0xNN`, bit numbering convention MSB..LSB 0-indexed, access modes `RO`/`WO`/`RW`, handling reserved bits, handling multi-byte registers, citing exact `source_page`).
  2. Full canonical JSON Schema (`schemas/register_ir.schema.json`).
  3. Two compact, gold-standard worked examples (one I2C 8-bit sensor register excerpt + one 16-bit big-endian ADC register excerpt) showing exact bitfield `[msb, lsb]` extraction and `init_sequence` formatting.
- The **user** message placed strictly AFTER the prefix contains only:
  - Chip metadata (`chip_id`, `part_number`, `vendor`, `expected_protocol`, explicit list of 1-indexed page numbers attached).
  - The attached media blocks (`input_file` or 150-DPI `input_image`) for those pages.

---

## 2. Stage 2 — Parallel IR Extraction (`src/spec2driver/extract.py`)
### Chunking
- Take the sorted `kept_pages` from `work/<chip_id>/triage.json`.
- Always include `bus_protocol` pages (max 2–3 pages) in the first chunk, and split remaining `register_map` / `bitfield_detail` / `init_sequence` pages into chunks of `CHUNK_SIZE = 8` pages.
- If `ContextBudgetError` (`> 195K` input tokens) is raised, halve chunk size dynamically (`8 -> 4 -> 2`).
- Dispatch chunks with:
  - `reasoning.effort = "low"`
  - `max_output_tokens = 16384`
  - Structured JSON output conforming to `schemas/register_ir.schema.json`

### Extraction Precision Rules (Encoded in Developer Prefix)
1. **Addresses & Values:** Always lowercase/uppercase consistent `0x`-prefixed hex strings (normalizer converts to uppercase `0x00`..`0xFF` or `0x0000`..`0xFFFF`).
2. **Reserved Bits:** Do NOT emit `reserved` / `unused` / `n/a` bits as named fields in `fields[]` (avoids clutter and duplicate `"reserved"` field names). Only emit functional fields.
3. **Register Width & Multi-Byte Registers:** If a datasheet lists `TEMP_MSB (0xFA)` and `TEMP_LSB (0xFB)` as separate 8-bit registers, emit them as separate 8-bit registers (`width_bits: 8`). If a single register address (e.g., `INA219` `CONFIG` at `0x00`) returns 16 bits, emit `width_bits: 16` with `byte_order: "big"` or `"little"`.
4. **Access Modes:** Map datasheet conventions: `R`, `R/O`, `Read Only` -> `"RO"`; `W`, `W/O`, `Write Only` -> `"WO"`; `R/W`, `RW`, `R/W1C` -> `"RW"`.
5. **Chip ID & Init Sequence:** Extract `chip_id_check` if the datasheet documents a WHO_AM_I / ID / DEVICE_ID register with a fixed expected value. Extract a concrete, safe 1–4 step `init_sequence` (e.g., wake from sleep / set normal mode / enable measurement) targeting valid `RW`/`WO` registers.
6. **Source Page Grounding:** Every register, `chip_id_check`, and `init_sequence` step MUST include the exact 1-indexed `source_page` from the supplied page list so Stage 4 can crop that exact page on error.

---

## 3. Deterministic Multi-Chunk Merger
When a chip has multiple extraction chunks, merge them deterministically:
1. **Bus metadata:** Prefer the chunk that included `bus_protocol` pages; merge `i2c_addresses` as deduplicated sorted list.
2. **Registers:** Group by normalized integer register address (`int(addr, 16)`):
   - If the same register appears in both a summary table chunk (`fields == []`) and a detail chunk (`fields != []`), keep the richer entry (more fields, non-null `reset_value`, detailed `description`, detail `source_page`).
   - If two chunks conflict on `width_bits` or `access` for the same address, keep the detail-page entry AND append an entry to `merge_conflicts` so Stage 4 can inspect if invariants fail.
   - Sanitize register names (`UPPER_SNAKE_CASE`, valid Rust identifier—prefix `REG_` if starting with a digit) and field names (`lower_snake_case`, deduplicate if needed, avoid Rust keywords like `type`, `mode` -> `type_`, `match_`).
3. **Chip ID & Init Sequence:** Take first non-null `chip_id_check`; concatenate and deduplicate `init_sequence` steps in order.
4. Validate final merged object with `RegisterMapIR.model_validate(...)` and write atomically to `work/<chip_id>/ir_raw.json`.
