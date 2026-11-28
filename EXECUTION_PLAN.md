# EXECUTION_PLAN.md — Wave-by-Wave SDD Build Plan

**Schedule Window:** Saturday, Nov 28, 2026 -> Wednesday, Dec 2, 2026 (9:00 PM ET / 6:00 PM PST).
**Rule:** Execute strictly in order. Do not advance to Wave `N+1` until every verification command in Wave `N` exits `0`. Mark `[x]` as you complete items.

---

## Wave 0 — Project Scaffolding, Schemas & Models (Offline, $0.00)
**Specs to read:** `specs/00-system-architecture.md`, `schemas/*.json`
- [x] Initialize Python 3.12+ project (`pyproject.toml`) with dependencies (`openai`, `pydantic`, `pymupdf`, `jinja2`, `typer`, `rich`, `httpx`, `jsonschema`, `pytest`, `pytest-asyncio`, `ruff`, `mypy`) and install in editable mode.
- [x] Verify Rust toolchain is available (`rustc --version`, `cargo --version`).
- [x] Implement `src/spec2driver/__init__.py`, `src/spec2driver/config.py`, and `src/spec2driver/models.py` mirroring all 5 schemas in `schemas/`.
- [x] Add `tests/conftest.py` and schema round-trip validation tests.
- **Wave 0 Gate:**
  ```bash
  ruff check src tests
  pytest -q tests/test_models.py
  ```

---

## Wave 1 — Budget Ledger & Meta Model API Client (Offline Tests -> Live Smoke ~$0.05)
**Specs to read:** `specs/01-api-and-budget-ledger.md`
- [ ] Implement `src/spec2driver/ledger.py` (SQLite `BEGIN IMMEDIATE` atomic cap at `$8.50`, exact `<=200K` vs `>200K` pricing math, append-only `traces/trace.jsonl`).
- [ ] Implement `src/spec2driver/ember_client.py` (`AsyncOpenAI` -> `https://api.meta.ai/v1`, explicit `reasoning.effort` enforcement, pre-flight `POST /v1/responses/input_tokens` `<= 195_000` guard, 429/5xx backoff).
- [ ] Implement `tests/test_ledger.py` and `tests/test_ember_client.py` (fully mocked).
- [ ] Implement `scripts/check_budget.py`.
- **Wave 1 Offline Gate:**
  ```bash
  pytest -q tests/test_ledger.py tests/test_ember_client.py
  ```
- [ ] **Live Connectivity Check (requires `MODEL_API_KEY` in `.env`):** Run a 1-call ping verifying `muse-ember-1.0`, `usage.input_tokens`, `usage.output_tokens`, and `traces/trace.jsonl` write.

---

## Wave 2 — Static Invariants, Deterministic Rust Codegen & Verifier (Offline, $0.00)
**Specs to read:** `specs/04-rust-codegen-contract.md`, `specs/05-verify-and-self-heal.md`
- [ ] Implement `src/spec2driver/invariants.py` (Gate 1a: duplicate address/name, bit overlap, width/shift overflow, reset overflow, RO write check, I2C addr check).
- [ ] Create Jinja2 templates in `templates/`:
  - `workspace_Cargo.toml.j2`
  - `crate_Cargo.toml.j2`
  - `regs.rs.j2`
  - `lib.rs.j2`
  - `bus_sim.rs.j2`
- [ ] Implement `src/spec2driver/codegen.py` and `src/spec2driver/verifier.py` (Gate 1a + Gate 1b `cargo test --lib` + Gate 2 `cargo test --test bus_sim` + `cargo --message-format=json` parser).
- [ ] Create verified `ground_truth/bme280.json` and `ground_truth/ina219.json` fixtures.
- [ ] Implement `tests/test_invariants.py` and `tests/test_codegen.py` (runs real `cargo test` on generated crates from fixture IRs with `$0.00` API spend).
- **Wave 2 Gate:**
  ```bash
  pytest -q tests/test_invariants.py tests/test_codegen.py
  ```

---

## Wave 3 — PDF Tools, Modality Probe, Stage 1 Triage & Stage 2 Cached Extraction (~$0.25)
**Specs to read:** `specs/02-pdf-ingest-and-triage.md`, `specs/03-register-ir-and-extraction.md`
- [ ] Implement `src/spec2driver/pdf_tools.py` (page counts, sub-PDF byte slicing, 150-DPI and 200-DPI grayscale PNG rendering, targeted page cropping).
- [ ] Implement `src/spec2driver/prompts.py` (byte-identical static prefix builders for triage, extraction, and repair—zero dynamic interpolation in prefix).
- [ ] Implement `src/spec2driver/triage.py` (Stage 1: `reasoning.effort="minimal"`, 12–15 page windows, atomic `triage.json` checkpoint).
- [ ] Implement `src/spec2driver/extract.py` (Stage 2: `reasoning.effort="low"`, cached prefix, 6–10 kept pages per chunk, Pydantic validation, deterministic multi-chunk merge, atomic `ir_raw.json` checkpoint).
- [ ] Download `BME280`, `INA219`, and `ADS1115` datasheets and run `spec2driver smoke --chip bme280` to probe native PDF vs 150-DPI PNG fidelity and lock `SPEC2DRIVER_INGEST_MODE`.
- **Wave 3 Gate:**
  - `bme280`, `ina219`, and `ads1115` run through Triage -> Extract -> Codegen -> Verify.
  - `python scripts/check_budget.py` shows `cached_tokens > 0` across extraction calls and spend `< $0.40`.

---

## Wave 4 — Stage 4 `xhigh` Self-Healer & Async Pipeline Orchestrator (~$0.20)
**Specs to read:** `specs/05-verify-and-self-heal.md`, `specs/00-system-architecture.md`
- [ ] Implement `src/spec2driver/healer.py` (extracts failing register/page -> 200-DPI crop of `page ± 1` -> `reasoning.effort="xhigh"` -> applies `RepairPatch` -> re-runs codegen + verifier; max 2 retries/chip).
- [ ] Implement `src/spec2driver/pipeline.py` (asyncio semaphore concurrency, checkpoint resume, per-chip status events for Rich TUI).
- [ ] Implement `tests/test_healer.py` (offline mocked repair test + live self-heal test using a deliberately corrupted fixture register).
- **Wave 4 Gate:**
  ```bash
  pytest -q tests/test_healer.py
  ```
  - Live self-healing demo test turns a broken IR into a green `cargo test` in 1–2 `xhigh` repair passes.

---

## Wave 5 — Full 35-Chip Corpus, Gate 3 Ground-Truth Bench & Cascade Ablation (~$2.50–$3.80)
**Specs to read:** `specs/06-ground-truth-and-ablation.md`
- [ ] Implement `scripts/fetch_datasheets.py` using `datasheets/manifest.template.json` to fetch 30–40 real public PDFs, verify valid PDFs & SHA-256 hashes, and write `datasheets/manifest.json`. (Replace any dead/blocked URL with an equivalent open-access TI/Bosch/Microchip/ST/Analog datasheet.)
- [ ] Build all 10 verified ground-truth JSONs in `ground_truth/` (`bme280`, `bmp280`, `mpu6050`, `ina219`, `ads1115`, `ssd1306`, `lsm6ds3`, `sht31`, `mcp23017`, `vl53l0x`) verified against real public Rust crates / manufacturer datasheets.
- [ ] Implement `src/spec2driver/benchmark.py` and `tests/test_benchmark.py` (Gate 3 F1 scorer + 5-chip Cascade vs All-`xhigh` ablation runner).
- [ ] Execute full batch run across all 30–40 datasheets (`spec2driver run --manifest datasheets/manifest.json --concurrency 6`).
- [ ] Execute Gate 3 benchmark (`spec2driver bench`) and 5-chip ablation (`spec2driver ablation`).
- **Wave 5 Gate:**
  ```bash
  pytest -q
  cargo test --manifest-path generated_crates/Cargo.toml --workspace
  python scripts/check_budget.py
  ```
  - `traces/benchmark_report.json` populated with real metrics.
  - Cumulative spend strictly `< $6.50` (leaving >= `$2.00` buffer for demo takes and polish).

---

## Wave 6 — Rich CLI, Demo Readiness, README & Submission Audit (~$0.30–$0.50)
**Specs to read:** `specs/07-cli-demo-and-submission.md`
- [ ] Polish `src/spec2driver/cli.py` (`smoke`, `run`, `verify`, `bench`, `ablation`, `budget`, `demo-reset`) with Rich live progress table, cache-hit %, live `$0.0000` spend ticker, and Gate 1/2/3 pass badges.
- [ ] Implement `scripts/demo_reset.py` to clean a 3-chip demo workspace (`bme280`, `ina219`, `ads1115`) without touching the full 35-chip `generated_crates/` or wiping `traces/trace.jsonl`.
- [ ] Generate publication-grade `README.md` with architecture diagram, real benchmark tables, ablation numbers, unit economics, and exact CLI reproduction commands.
- [ ] Run full offline + security hygiene audit (no secrets, clean `git status`, reproducible `cargo test --workspace`, `traces/trace.jsonl` valid JSONL).
- **Wave 6 Gate:**
  - Dry-run the 3-minute demo end-to-end (`spec2driver run --demo` + `cargo test --workspace` + `spec2driver bench`).
  - Confirm `python scripts/check_budget.py` reports total spend strictly `< $8.50`.
