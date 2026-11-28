# Spec 05 — 3-Gate Verification & Closed-Loop `xhigh` Self-Healing

## 1. The 3 Verification Gates

| Gate | Implemented In | What It Proves |
| :--- | :--- | :--- |
| **Gate 1a — Static IR Invariants** | `src/spec2driver/invariants.py` | Zero duplicate names/addresses, zero overlapping bitfields, `0 <= lsb <= msb < width_bits`, `reset_value <= (1 << width_bits) - 1`, `init_sequence` never writes `RO` or unknown registers, valid I2C address when `protocol == "i2c"`. |
| **Gate 1b — Compiler & Unit Tests** | `verifier.py` (`cargo test --lib`) | Generated `#![no_std]` crate compiles cleanly with zero errors and passes all bitfield masking & non-overlap unit tests. |
| **Gate 2 — Mock Hardware Bus Simulation** | `verifier.py` (`cargo test --test bus_sim`) | `embedded-hal-mock` verifies exact I2C/SPI wire transactions for chip-ID handshake, `init()` sequence, endianness, and RW round-trips, with `bus.done()` asserting zero extra/missing bus ops. |
| **Gate 3 — Ground-Truth Benchmark** | `benchmark.py` (Spec 06) | Objective Precision/Recall/F1 against 10 real open-source Rust hardware drivers. |

---

## 2. Verifier (`src/spec2driver/verifier.py`)
`verify_chip(chip_id: str, ir: RegisterMapIR, crate_dir: Path) -> VerifyReport`:
1. Run `invariants.check_ir(ir)` -> returns list of `VerificationFailure(gate="gate1a", register_name, source_page, error_text)`.
   - If Gate 1a fails, stop early and return failures immediately (no need to invoke `cargo` yet).
2. Run `codegen.generate_crate(ir, crate_dir)`.
3. Execute `cargo test --manifest-path <crate_dir>/Cargo.toml --lib --message-format=json` with shared `CARGO_TARGET_DIR` (e.g., `work/cargo_target`).
   - Parse compiler diagnostic JSON lines (`reason == "compiler-message"` and `level == "error"`).
   - Map any error back to `register_name` and `source_page` by inspecting line context/identifiers against `ir.registers`.
4. Execute `cargo test --manifest-path <crate_dir>/Cargo.toml --test bus_sim`.
   - Capture failing test names and assertion panic messages; map to `chip_id_check`, `init_sequence`, or specific register.
5. Return structured `VerifyReport(chip_id, gate1a_pass, gate1b_pass, gate2_pass, repair_attempts, failures)`.

---

## 3. Closed-Loop Self-Healer (`src/spec2driver/healer.py`)
Triggered ONLY when `VerifyReport.all_passed == False`.

### Repair Loop (Max `MAX_RETRIES = 2` per chip)
1. **Localize:** Collect unique `source_page` numbers from `report.failures` (plus `source_page - 1` and `source_page + 1` clamped to `[1, page_count]` if a table spans a page break; cap at 3 pages total per repair call).
2. **High-Res Crop:** Render those exact pages at **200 DPI grayscale PNG** via `pdf_tools.render_page_png_bytes(..., dpi=200)` so fine subscripts, bit numbers, and footnote superscripts are crystal clear.
3. **Targeted `xhigh` Repair Call:**
   - Send compact repair prompt (`prompts.build_repair_prefix()`) with:
     - The exact failing `VerificationFailure` list (gate + error text)
     - The current JSON slice of ONLY the affected register(s), `bus`, `chip_id_check`, and `init_sequence`
     - The 200-DPI cropped page images
   - Model settings: `reasoning.effort = "xhigh"`, `max_output_tokens = 24576`.
   - Output validated against `schemas/repair_patch.schema.json`.
4. **Apply Patch Deterministically:**
   - Replace/update specified registers by `name` or `address`, remove invalid duplicate/phantom registers if requested, update `bus` / `chip_id_check` / `init_sequence` if provided.
   - Re-validate full IR with `RegisterMapIR.model_validate(...)`.
5. **Re-Verify:** Re-run `codegen` + `verifier`.
   - If `all_passed == True`, save repaired IR to `generated_crates/<chip_id>/ir.json`, record `healed_on_attempt = attempt`, and exit green!
   - If still failing after `MAX_RETRIES = 2`, move crate to `generated_crates_failed/<chip_id>/` and record honest failure details in `work/<chip_id>/verify_report.json`.

### Budget Guard for Repairs
Track cumulative spend on `stage == "repair"` in `BudgetLedger`. If repair spend exceeds `$1.50` total across the run, skip further repairs and log `repair_budget_capped=True`.

---

## 4. Demoable Self-Heal Test Case (`tests/test_healer.py` & Demo Mode)
Include a deterministic CLI flag `--inject-demo-fault` (strictly for demonstrating Stage 4 recovery on a known test run, clearly labeled in terminal output as `[DEMO FAULT INJECTION]`):
- Alternatively (even better for live demo): verify whether any real datasheet naturally triggers a Stage 4 repair during batch runs and showcase a **genuine, organic self-heal** from the real dataset! Keep `--inject-demo-fault` purely as an optional test harness verification flag in `tests/test_healer.py`.
