# spec2driver

> **{{corpus.total_chips}} real semiconductor datasheets, {{corpus.total_pdf_pages}} PDF pages, compiled into `#![no_std]` unit-tested Rust drivers for ${{spend.total_cost_usd}} on Meta Muse Ember.**
>
> Gate 3 ground-truth register F1: **{{gate3.macro.register_f1}}** (macro, {{gate3.chip_count}} chips) · prompt cache hit rate: **{{spend.cache_hit_pct}}%** · calls over 200K input tokens: **{{spend.calls_over_200k}}**

Built for the **Meta Muse Ember Hackathon** (Nov 23 – Dec 2, 2026). Every number in this README is
rendered by [`scripts/render_readme.py`](scripts/render_readme.py) directly from committed artifacts
(`traces/trace.jsonl`, `traces/benchmark_report.json`, `generated_crates/*/ir.json`,
`work/*/verify_report.json`). Report generated at `{{report.generated_at_utc}}`.

---

## What it is

`spec2driver` is a Unix CLI that reads messy, multi-page vendor PDF datasheets — register tables,
bitfield diagrams, I2C/SPI protocol descriptions, power-on init sequences — and compiles them into
verified Rust hardware drivers:

- `#![no_std]`, `embedded-hal = "1.0"` drivers with typed registers, bitfield masks, reset-value
  constants and compile-time RO/WO/RW access enforcement;
- unit tests plus `embedded-hal-mock` bus-simulation tests generated for every chip;
- a closed-loop self-healing step that sends only the failing datasheet page back to the model;
- a ground-truth benchmark and a cost ablation that measure how well and how cheaply all of this works.

The LLM only *extracts structured data*. All Rust code comes from deterministic Jinja2 templates, so
the generated code can be reproduced and audited, and the codegen stage spends zero tokens.

## Architecture — 5-stage DAG

```mermaid
flowchart TD
    PDF["datasheets/pdfs/*.pdf"] --> S1
    S1["Stage 1 · Page triage<br/>PyMuPDF windows → muse-ember-1.0 @ effort=minimal<br/>drops packaging / thermal / mechanical pages"] --> S2
    S2["Stage 2 · Cached structured extraction<br/>byte-identical prefix (rules + schema + examples)<br/>muse-ember-1.0 @ effort=low → RegisterMapIR"] --> S3
    S3["Stage 3 · Deterministic Rust codegen<br/>Jinja2 templates · ZERO LLM tokens<br/>Cargo.toml · regs.rs · lib.rs · tests/bus_sim.rs"] --> S4
    S4{"Stage 4 · 3-gate verification<br/>1a invariants · 1b cargo test --lib · 2 bus_sim"}
    S4 -- "fail" --> H["Self-heal<br/>200-DPI crop of failing source page<br/>muse-ember-1.0 @ effort=xhigh → RepairPatch<br/>(max 2 retries)"]
    H --> S3
    S4 -- "pass" --> S5["Stage 5 · Gate 3 benchmark + ablation<br/>ground_truth/*.json F1 · Cascade vs All-xhigh<br/>traces/benchmark_report.json"]
```

```text
PDFs ─► [1] triage (minimal) ─► [2] cached extract (low) ─► [3] Jinja2 codegen (0 tokens)
                                                                  │
                                       ┌──── fail ── [4] Gates 1a/1b/2 ◄──┐
                                       ▼                    │ pass        │
                              xhigh self-heal (page crop) ──┘             │
                                       └──────── RepairPatch ─► re-render ┘
                                                            ▼
                                       [5] Gate 3 F1 benchmark + cost ablation
```

## How Muse Ember is used

| Technique | What it does | Measured result |
| :--- | :--- | :--- |
| **Reasoning-effort cascade** | `minimal` for page triage, `low` for extraction, `xhigh` only for targeted repairs, with an explicit `reasoning.effort` on every call | see [spend by effort](#spend-by-reasoning-effort) |
| **Automatic prefix caching** | Stage 2 prompts share a byte-identical static prefix (rules + `register_ir.schema.json` + examples), so repeated prefix tokens are billed at **$0.004/1M** instead of $0.10/1M. **Deviation from our frozen spec:** the spec said to pass no caching parameters, but Meta's docs describe `prompt_cache_key` as a routing hint, and on our first live probe two identical-prefix calls without it read **0** cached tokens. The client therefore sends `prompt_cache_key` = a hash of the static prefix only (no chip data); with it, the second call read **5,364 of 5,439** input tokens from cache (`stage=smoke` records in `traces/trace.jsonl`). A warm-up gate lets the first call per prefix finish before its concurrent siblings start. `prompt_cache_retention` is never sent. | {{spend.total_cached_tokens}} cached input tokens ({{spend.cache_hit_pct}}% hit rate), saving ${{spend.cache_savings_usd}} |
| **Pre-flight token guard** | Every request is counted before it is sent and must be **≤ 195,000** input tokens, so no call ever reaches the 3× long-context tier (> 200K) | largest pre-flight count {{spend.max_preflight_tokens}}; largest billed input {{spend.max_input_tokens}}; calls > 200K: **{{spend.calls_over_200k}}** |
| **`$8.50` ledger kill switch** | A SQLite + JSONL `BudgetLedger` reserves estimated cost before each call and refuses any call that could cross the hard cap | ${{spend.total_cost_usd}} of ${{spend.hard_cap_usd}} used ({{spend.cap_used_pct}}%), ${{spend.remaining_usd}} remaining |
| **Triage page dropping** | Only register, bus and init pages are sent to extraction | {{corpus.dropped_pages}} of {{corpus.total_pdf_pages}} pages dropped ({{corpus.pages_dropped_pct}}%) |

## Results

### Corpus results per chip

{{corpus.total_chips}} chips · Gate 1a pass: {{corpus.gate1a_pass_count}} · Gate 1b pass: {{corpus.gate1b_pass_count}} ·
Gate 2 pass: {{corpus.gate2_pass_count}} · self-healed: {{corpus.healed_chips_count}} · failed: {{corpus.failed_count}} ·
{{chips.total_registers}} registers extracted in total.

{{table:corpus}}

Per-chip cost counts only the production stages (`triage`, `extract`, `repair`).

### Gate 3 — ground-truth differential benchmark

Predicted register maps are compared against `ground_truth/*.json` reference maps. These were transcribed from
the manufacturer datasheets by AI agents during the build and cross-checked against established open-source Rust
driver crates (`ground_truth/SOURCES.md`, `ground_truth/crate_refs/`, `scripts/crosscheck_ground_truth.py`);
they were not independently reviewed by a human.
Registers are matched by integer address, so a naming difference never counts as an error.

{{table:gate3}}

Macro averages leave out chips whose metric has an empty denominator (for example, no reset values in the ground truth).

### Ablation — Cascade vs All-`xhigh`

The baseline sends every page (no triage) to extraction at `reasoning.effort="xhigh"`. The Cascade
numbers are the production run for the same chips, so no tokens were spent twice. Calls made during
`spec2driver run --demo` takes (logged in `traces/demo_runs.json`) are excluded from per-chip production costs
because they re-pay the demo chips; they are still included in every total-spend figure.

{{table:ablation}}

### Spend by stage

{{table:spend_by_stage}}

### Spend by reasoning effort

{{table:spend_by_effort}}

### Unit economics

| Metric | Value |
| :--- | ---: |
| Total spend, all stages incl. smoke & ablation ($) | {{spend.total_cost_usd}} |
| Production pipeline spend ($) | {{unit.production_cost_usd}} |
| Production cost per chip ($) | {{unit.cost_per_chip_usd}} |
| Production cost per PDF page ($) | {{unit.cost_per_page_usd}} |
| Production cost per kept page ($) | {{unit.cost_per_kept_page_usd}} |
| Chips per dollar | {{unit.chips_per_dollar}} |
| API calls (errors) | {{spend.total_calls}} ({{spend.error_calls}}) |
| Input tokens (uncached / cached) | {{spend.total_input_tokens}} ({{spend.uncached_input_tokens}} / {{spend.total_cached_tokens}}) |
| Prompt cache hit % | {{spend.cache_hit_pct}} |
| Savings from cache reads ($) | {{spend.cache_savings_usd}} |
| Output / reasoning tokens | {{spend.total_output_tokens}} / {{spend.total_reasoning_tokens}} |
| First / last API call (UTC) | {{spend.first_call_utc}} / {{spend.last_call_utc}} |

## Verification gates

| Gate | Check | Tooling |
| :--- | :--- | :--- |
| **1a** | Static IR invariants: unique addresses, bitfields inside the register width with no overlaps, valid reset values, consistent bus config | `invariants.py` |
| **1b** | Generated crate compiles and its unit tests pass (register consts, masks, reset values) | `cargo test --lib` |
| **2** | Bus-simulation tests: chip-ID check, init sequence and accessors emit the exact expected I2C/SPI transactions | `cargo test --test bus_sim` + `embedded-hal-mock` |
| **3** | Differential F1 against datasheet-transcribed, crate-cross-checked ground-truth register maps | `spec2driver bench` |

If any of Gates 1a, 1b or 2 fails, the healer finds the failing register's `source_page`, crops that
page at 200 DPI, and asks for a `RepairPatch` at `xhigh`. It then re-renders and re-verifies, with at
most 2 retries. Chips that still fail are moved to `generated_crates_failed/` and listed below; they
are never hidden.

## Workbench

```bash
spec2driver ui            # http://127.0.0.1:8421, opens the browser (--port, --no-open)
```

A local Compiler & Verification Workbench (Starlette + SSE, zero-build vanilla HTML/CSS/JS, no external assets).
Engineers can upload any memory-mapped I2C/SPI PDF datasheet (drag-and-drop, vendor PDF URL, or raw datasheet on disk),
inspect the auto-detected part metadata and page-1 preview before spending a token, and compile it live through
`muse-ember-1.0` into an isolated workspace crate. Pick any of the 36 corpus crates or live-compiled drivers: the left
pane renders the real datasheet page (with zoom and page-jump strip) and the right pane shows `regs.rs`, `lib.rs`,
`tests/bus_sim.rs`, `Cargo.toml`, a copy-ready `#![no_std]` `quickstart.rs`, and `ir.json`. Click any register or
`// @reg` line to jump to its `source_page` and compose bitfields/wire bytes interactively, edit `ir.json` to rebuild
and re-verify locally (`$0.00`), stream real `cargo test` output (`$0.00`), or download a standalone buildable crate
(`.zip`). Paid compiles require an explicit confirmation backed by a one-time server nonce, run one job at a time, and
refuse non-localhost origins. `Corpus & Benchmarks` shows the Gate 3 scores, ablation, recent trace rows, and
workspace-wide verification actions.

## Reproduce

```bash
uv venv -p 3.12
uv pip install -e '.[dev]'
source .venv/bin/activate
cp .env.example .env               # set MODEL_API_KEY (never committed)
python scripts/fetch_datasheets.py # download the 36 public PDFs into datasheets/pdfs/ (SHA-256 verified)

spec2driver smoke --chip bme280 --probe-modalities
spec2driver run --manifest datasheets/manifest.json --concurrency 6
spec2driver demo-reset && spec2driver run --demo   # 3-chip live demo into demo_output/ (concurrency 12)
spec2driver ui                                     # local workbench at http://127.0.0.1:8421
cargo test --manifest-path generated_crates/Cargo.toml --workspace
spec2driver bench
spec2driver ablation
python scripts/check_budget.py

python scripts/render_readme.py    # re-render this README from the artifacts
```

spec2driver is a live system: every compile request (`smoke`, `run`, `ablation`) calls `muse-ember-1.0` and is billed through `EmberClient` → `BudgetLedger` (pre-flight token count, reservation, exact-usage commit, append-only `traces/trace.jsonl`). There is no cached or mock mode for the product path. The quality gates (`pytest -q`, `ruff check`, `mypy src scripts`, `cargo test`) are the deterministic verification layer: they check the code and the generated crates and make no model call. See [docs/FEATURE_MAP.md](docs/FEATURE_MAP.md).

## Repository layout

```text
src/spec2driver/        pipeline: triage, extract, codegen, verifier, healer, benchmark, ledger, runner, cli
src/spec2driver/web/    workbench UI served by `spec2driver ui` (webui.py)
schemas/                frozen JSON Schemas (RegisterMapIR, RepairPatch, TraceRecord, BenchmarkReport, …)
specs/                  design specs 00–07
datasheets/             manifest.json (URLs + SHA-256); PDFs fetched locally, not committed
ground_truth/           Tier-1 reference register maps for Gate 3
generated_crates/       Cargo workspace of drivers that pass Gate 1b
generated_crates_failed/ chips that failed after 2 repair retries
traces/                 trace.jsonl (every API call), benchmark_report.json
scripts/                check_budget.py, render_readme.py, crosscheck_ground_truth.py
docs/                   README.template.md, INTERFACES.md
tests/                  deterministic gates: unit, property-based (Hypothesis), architecture and hygiene
```

## Honest limitations

Chips that did not pass every gate:

{{corpus.failed_chips_list}}

- Gate 3 covers only the {{gate3.chip_count}} Tier-1 chips that have ground-truth reference maps (agent-transcribed from datasheets, crate-cross-checked, not human-reviewed). Other chips are checked only by Gates 1a/1b/2.
  Those gates show a driver is internally consistent and behaves correctly on a simulated bus, but not that every value matches the datasheet.
- Gate 2 runs against a mocked bus (`embedded-hal-mock`), not real silicon.
- Command-stream devices (for example, OLED controllers that use command sets) are out of scope; only memory-mapped register chips are supported.
- Extraction is non-deterministic across model runs. The committed artifacts record one measured run.
- Triage dropped {{corpus.pages_dropped_pct}}% of pages on this corpus, below the 65–80% the design targeted.
- The prompt cache hit rate ({{spend.cache_hit_pct}}%) is modest. Only the ~5K-token static prefix is shareable; page
  images are unique per call and dominate input tokens.
- The cascade is {{ablation.cost_reduction_x}}x cheaper than the all-`xhigh` baseline on these 5 chips, a smaller
  gap than the design anticipated. Input tokens dominate cost here, and triage removes only about half the pages.
- Reset values stated only in prose (for example DS3231 power-on time/date values) are often missed; see the
  per-chip reset accuracy above.

## Hackathon compliance

- Built during the Meta Muse Ember Hackathon, Nov 23 – Dec 2, 2026.
- Every Muse Ember call is logged in `traces/trace.jsonl` ({{spend.total_calls}} calls, ${{spend.total_cost_usd}} total); `python scripts/check_budget.py` audits it.
- Measured total spend: ${{spend.total_cost_usd}}. The ledger enforces a local `$8.50` hard cap, under the `$10.00` limit.
- Spend from {{spend.archived_files}} superseded parallel branch(es) on the same API key is kept in `traces/archive/` ({{spend.archived_calls}} calls, ${{spend.archived_cost_usd}}; audit with `python scripts/check_budget.py traces/archive/<file>`). Total across all branches: **${{spend.all_branches_cost_usd}}**, still under the `$10.00` limit.
- No secrets are committed: `.env` is gitignored, and the key is read only from the environment or `.env`.
- This README is generated; `python scripts/render_readme.py --check` fails if it has drifted from the artifacts.
