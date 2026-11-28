# Spec 00 — System Architecture

## 1. Objective
`spec2driver` compiles messy, multi-page semiconductor PDF datasheets (register tables, bitfield diagrams, I2C/SPI protocol descriptions, power-on init sequences) into verified, tested `#![no_std]` Rust hardware drivers using **Meta Muse Ember (`muse-ember-1.0`)**.

It is designed to prove two theses simultaneously:
1. **Scale the Real World:** Compiling 30–40 real hardware datasheets (thousands of PDF pages) end-to-end for **$2–$4 total** by combining page triage (`minimal`), automatic prompt prefix caching (`$0.004/1M` tokens), and deterministic Rust codegen.
2. **Best Frontier Build:** Pairing high-concurrency multimodal extraction with **3-layer automated verification** (static invariants -> `cargo test` + `embedded-hal-mock` bus simulation -> 10-chip ground-truth differential F1 benchmark) and closed-loop `xhigh` cropped-page self-healing.

---

## 2. 5-Stage Pipeline DAG

```text
[datasheets/pdfs/*.pdf]
        │
        ▼
Stage 1: PDF Page Triage (triage.py)
  • PyMuPDF slices PDF into 12–15 page windows (<195K tokens pre-flight checked)
  • muse-ember-1.0 @ reasoning.effort="minimal"
  • Drops 65–80% irrelevant pages (mechanical drawings, thermal curves, packaging)
  • Checkpoint: work/<chip_id>/triage.json
        │
        ▼
Stage 2: Cached Structured IR Extraction (extract.py)
  • Static byte-identical prefix (rules + register_ir.schema.json + 2 examples) -> $0.004/1M cache read
  • Only kept register/bus/init pages sent in 6–10 page chunks (<195K tokens)
  • muse-ember-1.0 @ reasoning.effort="low"
  • Deterministic merger deduplicates & normalizes into canonical RegisterMapIR
  • Checkpoint: work/<chip_id>/ir_raw.json
        │
        ▼
Stage 3: Deterministic Rust Codegen (codegen.py)  [ZERO LLM TOKENS]
  • Gate 1a: invariants.py checks static IR invariants
  • Renders Jinja2 templates into generated_crates/<chip_id>/
    - Cargo.toml (#![no_std], embedded-hal 1.0, embedded-hal-mock 0.11 eh1)
    - src/regs.rs (Register enum, typed bitfields, masks, reset consts)
    - src/lib.rs (Driver<BUS>, verify_chip_id, init, RO/WO/RW-enforced accessors)
    - tests/bus_sim.rs (Gate 1b static unit tests + Gate 2 mock bus transaction tests)
        │
        ▼
Stage 4: 3-Gate Verification & Closed-Loop Self-Healing (verifier.py + healer.py)
  • Runs Gate 1a (invariants) -> Gate 1b (`cargo test --lib`) -> Gate 2 (`cargo test --test bus_sim`)
  • On ANY failure:
    - Extracts failing register_name + source_page + compiler/test stderr
    - Crops source_page (and ±1 if needed) at 200 DPI
    - Calls muse-ember-1.0 @ reasoning.effort="xhigh" -> RepairPatch JSON
    - Applies patch -> re-runs Stage 3 & verification (max 2 retries per chip)
  • Checkpoint: generated_crates/<chip_id>/ir.json + work/<chip_id>/verify_report.json
        │
        ▼
Stage 5: Ground-Truth Differential Benchmark & Cost Ablation (benchmark.py)
  • Gate 3: Scores 10 Tier-1 chips against ground_truth/*.json (Precision / Recall / F1)
  • Ablation: Compares 5 chips under All-xhigh (no triage) vs Cascade (minimal -> cached low -> xhigh)
  • Output: traces/benchmark_report.json
```

---

## 3. Idempotency & Checkpoint Rules
Every chip workspace lives at `work/<chip_id>/` during processing and promotes passing crates to `generated_crates/<chip_id>/`.
- Write checkpoints atomically (`write to .tmp` -> `os.replace()`).
- Before invoking any API stage:
  - If `work/<chip_id>/triage.json` exists and validates against `TriageResult`, skip Stage 1 (unless `--force`).
  - If `work/<chip_id>/ir_raw.json` exists and validates against `RegisterMapIR`, skip Stage 2 (unless `--force`).
  - If `work/<chip_id>/verify_report.json` shows `all_passed == True`, skip Stage 4 repair (unless `--force`).
- **Workspace Integrity Rule:** Only crates that compile cleanly (`Gate 1b`) are included in `generated_crates/Cargo.toml` workspace members so `cargo test --workspace` never aborts on one outlier chip. Any chip failing after 2 repair retries is recorded honestly in `traces/benchmark_report.json` under `failed_chips` and isolated in `generated_crates_failed/<chip_id>/` for transparent reporting.

---

## 4. Concurrency Model
- Use `asyncio.Semaphore(concurrency)` (default `6`, CLI configurable `1..12`) for API fan-out.
- Muse Ember rate limits are `3,000 RPM` and `4,000,000 TPM`, so `concurrency=6..8` stays well within limits while keeping local PyMuPDF rendering and `cargo test` CPU usage smooth.
- Run `cargo test` subprocesses under a separate `asyncio.Semaphore(2)` (or `os.cpu_count() // 2`) so parallel Rust compilations do not thrash disk/RAM or contend on Cargo lockfiles (share a workspace `CARGO_TARGET_DIR` to reuse compiled `embedded-hal` & `embedded-hal-mock` artifacts across all 40 crates!).

---

## 5. Strict Scope Boundaries (Hackathon Ban List)
- **Do NOT build:** Web dashboards, Streamlit apps, chat UIs, vector-DB RAG pipelines, or single-image analyzers.
- **Primary UX:** Fast, reproducible Unix CLI (`spec2driver`) with Rich live terminal telemetry and real `cargo test --workspace` execution.
