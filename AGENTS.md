# AGENTS.md — `spec2driver` Spec-Driven Development Operating Manual

You are building **`spec2driver`** for the **Meta Muse Ember Hackathon (Cerebral Valley)**.
- **Deadline:** Wednesday, December 2, 2026 at 9:00 PM ET (6:00 PM PST).
- **Mission:** Build an end-to-end, fully verifiable compiler pipeline that ingests **30–40 real semiconductor PDF datasheets** and compiles them into **compiled, unit-tested, bus-simulated `#![no_std]` Rust driver crates** using **`muse-ember-1.0`** via the Meta Model API—staying strictly under **$8.50 hard local cap** (hackathon disqualification limit is **$10.00**).
- **Goal:** Compete for both **$2,500 Best Frontier Build** and **$2,500 Scale the Real World** by demonstrating real-world volume, prompt caching (`$0.004/1M`), adaptive reasoning cascades (`minimal` -> `low` -> `xhigh`), and 3-layer automated verification (`invariants` + `cargo test` + `embedded-hal-mock` + 10-chip ground-truth F1 benchmark).

---

## Non-Negotiable Rules & Guardrails

### 1. Budget Safety (Disqualification Prevention)
- **NEVER** make any Meta Model API call outside `src/spec2driver/ember_client.py` + `src/spec2driver/ledger.py`.
- **HARD CAP:** `SPEC2DRIVER_HARD_CAP_USD = 8.50` (default). Raise `BudgetExceededError` before issuing any API call once cumulative spend reaches `$8.50`.
- **NEVER** cross **200,000 input tokens** on any request. Above 200K input tokens, Muse Ember bills the **entire request** at 3x rates (`$0.30` input / `$0.012` cached / `$1.50` output per 1M). Every request MUST pass a pre-flight `POST /v1/responses/input_tokens` check enforcing `input_tokens <= 195_000`.
- **ALWAYS** pass an explicit `reasoning={"effort": ...}` parameter on every `muse-ember-1.0` request. Omitting it defaults to `"max"` and wastes output/reasoning tokens. Valid values: `"minimal"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`. **NEVER** pass `"none"` (unsupported; returns HTTP 400).
- **NEVER** pass unsupported reasoning-model parameters (`stop`, `logit_bias`, `logprobs`, `truncation="auto"`). Leave `temperature` unset (default `1.0`).
- **DO NOT** pass unsupported prompt-caching flags—Meta Model API caches stable prompt prefixes **automatically**. Instead, guarantee byte-identical static prefixes (instructions + schema + examples) placed first in `input`, with variable chip pages strictly last.

### 2. Spec-Driven Development (SDD) Discipline
- The files in `specs/` and `schemas/` are the **frozen source of truth**.
- **Read the relevant spec before writing code for any module.**
- Every JSON output from Muse Ember MUST validate against its corresponding JSON Schema in `schemas/` via Pydantic v2 (`src/spec2driver/models.py`).
- **Execute strictly in Wave order** (see `EXECUTION_PLAN.md`). Do NOT start Wave `N+1` until every automated pass criterion in Wave `N` passes cleanly.
- **Test offline first:** Waves 0, 1 (unit), and 2 MUST pass 100% offline with zero API spend before running live API smoke tests or batch runs.
- Update the checkboxes in `EXECUTION_PLAN.md` after completing each wave.

### 3. Hackathon Compliance & Anti-Patterns
- **NO** dashboards, NO Streamlit, NO basic RAG chatbots, NO single-image analyzers.
- **Public repo hygiene:** NEVER commit `.env`, API keys, or raw temporary scratch caches. Keep `traces/trace.jsonl` clean and reproducible.
- **Idempotency:** Every stage (`triage.json`, `ir_raw.json`, `ir.json`, `verify_report.json`) MUST write atomic checkpoints so re-running skips completed stages and never re-pays API tokens unless `--force` is explicitly passed.
- **Honest Metrics:** Never fabricate ground-truth scores, register counts, or token costs. Every number printed in `README.md`, CLI output, and `traces/benchmark_report.json` MUST be computed directly from real artifacts (`generated_crates/`, `ground_truth/`, `traces/trace.jsonl`).

---

## Tech Stack
- **Python:** 3.12+ managed with `uv` (or `venv` + `pip` if `uv` unavailable). Key deps: `openai>=1.60`, `pydantic>=2.10`, `pymupdf` (`fitz`), `jinja2`, `typer`, `rich`, `httpx`, `jsonschema`, `pytest`, `pytest-asyncio`, `ruff`, `mypy`.
- **Rust:** Stable `cargo` / `rustc` toolchain. Generated crates target `#![no_std]` with `embedded-hal = "1.0"` and dev-dependency `embedded-hal-mock = { version = "0.11", features = ["eh1"] }`.

---

## Repository Map & Spec Index
Read these specs in order as you implement each wave:
1. `EXECUTION_PLAN.md` — Wave-by-wave build order, shell verification commands, and progress tracker.
2. `specs/00-system-architecture.md` — 5-stage pipeline DAG, directory layout, idempotency, concurrency.
3. `specs/01-api-and-budget-ledger.md` — Meta Model API contract, pricing math, pre-flight `<195K` guard, SQLite + JSONL `BudgetLedger`.
4. `specs/02-pdf-ingest-and-triage.md` — PyMuPDF tools, Day 1 PDF vs PNG modality probe, Stage 1 `minimal` triage.
5. `specs/03-register-ir-and-extraction.md` — Prompt caching prefix contract, Stage 2 `low` structured IR extraction & merger.
6. `specs/04-rust-codegen-contract.md` — `#![no_std]` Rust crate layout, Jinja2 templates, `embedded-hal 1.0`, `embedded-hal-mock` tests.
7. `specs/05-verify-and-self-heal.md` — Gate 1a/1b/2 verification, `cargo` JSON stderr parsing, Stage 4 `xhigh` cropped-page repair loop.
8. `specs/06-ground-truth-and-ablation.md` — Gate 3 10-chip F1 benchmark + 5-chip Cascade vs All-`xhigh` ablation study.
9. `specs/07-cli-demo-and-submission.md` — Typer + Rich TUI, 3-minute live demo script, pre-submission verification checklist.

---

## Definition of Done (Full Project)
1. `pytest -q` passes 100% offline.
2. `ruff check src tests scripts` passes with zero errors.
3. `spec2driver smoke --chip bme280` passes live end-to-end (Triage -> Extract -> Codegen -> Gate 1 & 2 `cargo test`).
4. 30–40 real public datasheets processed end-to-end into `generated_crates/`.
5. `cargo test --workspace` passes across `generated_crates/` with zero failures.
6. Gate 3 ground-truth F1 scorecard (10 Tier-1 chips) and Cascade vs All-`xhigh` ablation report (5 chips) generated into `traces/benchmark_report.json` and rendered into `README.md`.
7. `python scripts/check_budget.py` confirms total spend across `traces/trace.jsonl` is strictly `< $8.50` and `cache_hit_rate > 0%`.
8. Demo reset + 3-chip live run (`spec2driver run --demo`) executes cleanly in `< 90s` with live cost ticker and passes all gates.
