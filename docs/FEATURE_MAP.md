# Feature map

The single vocabulary for what spec2driver does, where it lives, and what proves it works.

## Commands

| Command | Capability | Model call (billed) | Modules | Artifacts written |
| :--- | :--- | :--- | :--- | :--- |
| `spec2driver smoke --chip <id>` | One chip end to end: triage → extract → codegen → Gates 1a/1b/2 (+ `--probe-modalities` for the pdf/png/text ingest probe) | yes, `minimal` + `low` (+ `xhigh` repair if a gate fails) | `cli`, `triage`, `extract`, `pipeline`, `verifier`, `healer` | `work/<chip>/`, `generated_crates/<chip>/`, `traces/trace.jsonl` |
| `spec2driver run` | Batch-compile the 36-chip manifest with the Rich live dashboard | yes, every stage | `cli`, `dashboard`, `pipeline`, `triage`, `extract`, `healer` | `generated_crates/`, `generated_crates_failed/`, `work/<chip>/timing.json` |
| `spec2driver run --demo [--inject-demo-fault]` | 3-chip demo into `demo_output/`, optionally planting a labelled fault to show self-healing | yes | same as `run` | `demo_output/`, `traces/demo_runs.json` |
| `spec2driver ablation` | Cascade vs all-`xhigh`/no-triage baseline: free token estimate → capped ($1.50) baseline → report | yes, `xhigh` baseline | `ablation`, `benchmark` | `traces/benchmark_report.json`, `traces/ablation_tokens.json` |
| `spec2driver verify` | `cargo test --workspace` over the generated crates, per-crate table | no | `cli`, `verifier` | none |
| `spec2driver bench` | Gate 3: score `ir.json` against `ground_truth/*.json` | no | `benchmark` | `traces/benchmark_report.json` |
| `spec2driver budget` | Cumulative spend, by-stage cost, 200K-token audit | no | `cli`, `ledger` | none |
| `spec2driver ui [--port 8421] [--no-open]` | Compiler & Verification Workbench: datasheet page viewer beside the generated crate, register → `source_page` jumps, streamed `cargo test`, confirmed live demo compiles, Gate 3 / ablation / trace proof | only on a confirmed `Live Compile Demo`; cargo and read views make no model call | `webui`, `runner`, `pdf_tools`, `benchmark`, `web/` | `demo_output/`, `traces/demo_runs.json` on a live compile |
| `spec2driver demo-reset` | Delete `demo_output/` only | no | `scripts/demo_reset.py` | none |

Every billed call goes through `EmberClient.create_response`: free pre-flight count (≤ 195,000 tokens), conservative
reservation in the SQLite `BudgetLedger` ($8.50 hard cap), the Responses API call with an explicit
`reasoning.effort`, then exact usage committed and appended to `traces/trace.jsonl`.

## Per-chip state machine

```mermaid
stateDiagram-v2
    [*] --> Triage: PDF + manifest entry
    Triage --> Extract: kept pages (minimal effort, 12-page windows)
    Extract --> Gate1a: merged RegisterMapIR (low effort, chunked under 195K tokens)
    Gate1a --> Codegen: IR invariants hold
    Gate1a --> Repair: invariant violation
    Codegen --> Gate1b: crate rendered (deterministic, address-ordered)
    Gate1b --> Gate2: cargo build/test --lib, zero warnings
    Gate1b --> Repair: rustc error or warning
    Gate2 --> Promoted: bus_sim transactions match
    Gate2 --> Repair: bus_sim failure
    Repair --> Gate1a: RepairPatch applied (xhigh, localized pages)
    Repair --> Failed: 2 attempts exhausted or repair budget cap
    Promoted --> [*]: generated_crates/<chip>
    Failed --> [*]: generated_crates_failed/<chip>
```

## Module layers

Imports point strictly downward; `tests/test_code_hygiene.py` fails on any upward import.

| Layer | Modules |
| :--- | :--- |
| 0 | `config` |
| 1 | `models`, `errors` |
| 2 | `ledger`, `invariants`, `healer_patch`, `benchmark`, `checkpoint`, `pdf_tools`, `prompts`, `dashboard` |
| 3 | `ember_client`, `codegen` |
| 4 | `verifier`, `triage` |
| 5 | `extract`, `healer` |
| 6 | `pipeline` |
| 7 | `ablation` |
| 8 | `runner` (pipeline orchestration shared by the presentation tier) |
| 9 | `webui` (presentation: workbench server) |
| 10 | `cli` (presentation: command entry point) |

`codegen`, `verifier`, `invariants`, `healer_patch`, `healer`, `pipeline` and `benchmark` may never import
`ember_client`, `ledger`, `openai` or `httpx2`: the model is injected through `PipelineDeps`.

## Deterministic gates

| Rule | Enforced by |
| :--- | :--- |
| All model traffic through `EmberClient` → `BudgetLedger`; explicit effort; no forbidden params; append-only trace; cap ≤ $8.50 | `tests/test_architecture.py` |
| No comments, no `# type: ignore` / `# noqa` / `# pragma` | `tests/test_code_hygiene.py::test_no_comments_or_suppressions` |
| Layered imports; compile/verify layers never reach the network | `tests/test_code_hygiene.py` |
| No sleep-based race workarounds (only HTTP retry backoff may sleep) | `tests/test_code_hygiene.py::test_no_sleep_based_workarounds` |
| Zero mypy errors | `tests/test_code_hygiene.py::test_mypy_is_clean` |
| Ledger never lets spend + holds reach the cap; trace cumulative is monotonic | `tests/test_properties.py` (Hypothesis) |
| Codegen byte-identical regardless of register order; `apply_patch` idempotent; scoring bounded | `tests/test_properties.py` (Hypothesis) |
| Every workbench surface is pure white (`background` only `#ffffff`/`#fff`/`white`/`transparent`), light color scheme, no external assets | `tests/test_webui.py` |
| No comments in the workbench HTML/CSS/JS | `tests/test_code_hygiene.py::test_no_comments_in_web_assets` |
| Paid compiles need `confirm: true` + a single-use server nonce + API key; one job at a time; localhost Host/Origin only | `tests/test_webui.py` (fake runner, sockets blocked) |
| Generated drivers compile warning-free and pass bus simulation | `cargo test --workspace` (Gates 1b/2) |
| Extracted register maps match datasheet ground truth | `spec2driver bench` (Gate 3) |
