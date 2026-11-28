# Spec 07 — CLI UX, 3-Minute Demo Script & Submission Checklist

## 1. CLI Commands (`src/spec2driver/cli.py` using Typer + Rich)
1. `spec2driver smoke --chip bme280 [--probe-modalities]`
   - Verifies `MODEL_API_KEY`, tests PDF vs PNG ingest if `--probe-modalities`, runs 1 chip end-to-end through Gate 1 & 2, prints spend and cache stats.
2. `spec2driver run --manifest datasheets/manifest.json [--concurrency 6] [--chips bme280,ina219] [--demo] [--force]`
   - `--demo` runs a curated 3-chip fast showcase (`bme280`, `ina219`, `ads1115`) into `demo_output/` with Rich live telemetry so the live video demo never overwrites the pre-built full 35-chip `generated_crates/` workspace.
   - Displays a Rich `Live` dashboard in the terminal:
     - **Header Banner:** Model (`muse-ember-1.0`), Hard Cap (`$8.50`), Live Cumulative Spend (`$X.XXXX`), Prompt Cache Hit Rate (`XX.X%`), Tokens Saved.
     - **Worker Table:** `Chip | Pages (Kept/Total) | Stage | Effort | Gate 1a | Gate 1b | Gate 2 | Retries | Cost ($)`.
     - **Footer Summary:** Passed / Healed / Failed counts + total elapsed time.
3. `spec2driver verify --workspace generated_crates`
   - Runs `cargo test --workspace` offline and renders a clean Rich pass/fail summary table across all compiled crates.
4. `spec2driver bench`
   - Runs Gate 3 differential scoring against `ground_truth/*.json`, writes `traces/benchmark_report.json`, and prints a Rich accuracy table.
5. `spec2driver ablation`
   - Runs the 5-chip `all_xhigh_no_triage` baseline comparison against the production Cascade run, updates `traces/benchmark_report.json`, and prints the comparison table.
6. `spec2driver budget`
   - Prints cumulative spend, remaining budget under `$8.50` cap and `$10.00` limit, breakdown by stage (`triage`, `extract`, `repair`, `ablation`), total cached vs uncached input tokens, and confirms zero calls crossed 200K input tokens.
7. `spec2driver demo-reset`
   - Cleans `demo_output/` and demo checkpoints for a crisp demo recording take without deleting `generated_crates/` or `traces/trace.jsonl`.

---

## 2. 3-Minute Demo Video Storyboard (Target: 2:45–2:55)
- **0:00–0:20 — Hook & Scale Headline:** Terminal opens with `spec2driver budget` + `README.md` banner showing real numbers: *"35 real semiconductor datasheets, X,XXX PDF pages, compiled into `#![no_std]` unit-tested Rust drivers for $X.XX on Muse Ember."*
- **0:20–1:15 — Live End-to-End Compilation:** Run `spec2driver run --demo` live on 3 real PDFs (`BME280`, `INA219`, `ADS1115`). Show pages being triaged at `minimal`, prompt cache hit rate climbing above 60–80% at `$0.004/1M`, live spend ticking up pennies at a time, and Gate 1a/1b/2 badges turning green.
- **1:15–1:55 — Live Closed-Loop Self-Healing & Generated Rust Inspection:** Open a freshly generated crate (`src/regs.rs`, `src/lib.rs`, `tests/bus_sim.rs`) showing compile-time RO/WO safety and `embedded-hal-mock` bus transactions. Show a real Gate 1/2 failure caught and automatically repaired via 200-DPI page crop + `xhigh` reasoning turning `cargo test` green.
- **1:55–2:35 — Full Workspace Verification & Benchmark Proof:** Run `cargo test --workspace` across the full 35-chip `generated_crates/` workspace live on screen, then run `spec2driver bench` to show Gate 3 ground-truth F1 accuracy and the Cascade vs All-`xhigh` cost/token ablation table.
- **2:35–2:55 — Proof of Usage & Budget Compliance:** Show `traces/trace.jsonl` tail + `traces/meta_usage_screenshot.png` (Meta Model API Usage page filtered to Nov 23 – Dec 2, Muse Ember) proving exact spend well under `$10.00`.

---

## 3. Pre-Submission Hackathon Checklist (Due Dec 2, 9:00 PM ET)
- [ ] GitHub repository is **public** and contains zero secrets (`.env` excluded).
- [ ] `README.md` clearly states what was built during the hackathon (Nov 23 – Dec 2) with exact reproduction commands and real benchmark results.
- [ ] `traces/trace.jsonl` is committed and total spend is strictly `< $10.00` (and `< $8.50` local cap).
- [ ] `traces/meta_usage_screenshot.png` captured from Meta Model API Usage page (dates: Nov 23 – Dec 2, filtered to Muse Ember).
- [ ] Optional: If Muse Code was used for any development/verification pass, export trajectory via `/export` -> `Trajectory` and save to `traces/muse_trajectory.json`.
- [ ] 3-minute demo video uploaded and link verified publicly accessible.
