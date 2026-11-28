# Spec 06 — Gate 3 Ground-Truth Benchmark & Cascade Cost Ablation

## 1. Gate 3 — 10-Chip Ground-Truth Differential Benchmark (`src/spec2driver/benchmark.py`)

### Tier-1 Benchmark Chips (`ground_truth/*.json`)
Create verified reference register maps (conforming to `schemas/register_ir.schema.json`) for **10 widely used chips** with mature open-source drivers and clean public datasheets:
1. `bme280` (Bosch I2C/SPI environmental sensor)
2. `bmp280` (Bosch I2C/SPI pressure/temp sensor)
3. `mpu6050` (TDK/InvenSense 6-axis IMU)
4. `ina219` (Texas Instruments 16-bit I2C current/power monitor)
5. `ads1115` (Texas Instruments 16-bit I2C ADC)
6. `ssd1306` (Solomon Systech OLED controller — core command/config registers)
7. `lsm6ds3` (STMicroelectronics 6-axis IMU)
8. `sht31` (Sensirion I2C temp/humidity sensor — core command registers)
9. `mcp23017` (Microchip 16-bit I2C GPIO expander)
10. `vl53l0x` (STMicroelectronics ToF sensor — core ID & config registers)

> **Data Integrity Rule:** Every `ground_truth/<chip>.json` MUST be populated from the chip's real manufacturer datasheet / established open-source Rust driver (`bme280-rs`, `ina219`, `ads1x1x`, `mpu6050`, `mcp23017`, etc.) and checked by `invariants.py`. If any Tier-1 PDF is unavailable or uses command-stream rather than memory-mapped registers (e.g., `ssd1306` / `sht31` command sets), substitute a clean memory-mapped register chip with a mature Rust crate (e.g., `adxl345`, `lis3dh`, `ds3231`, `pca9685`, `tmp102`, `max30102`) so all 10 Tier-1 benchmarks are 100% apples-to-apples register-map chips!

### Exact Scoring Metrics (Per Chip & Macro-Averaged)
Normalize register addresses as integers (`int(addr, 16)`) so naming differences (`CTRL_MEAS` vs `CONTROL_MEAS`) never unfairly penalize an exact hardware match:
1. **Register Address Precision / Recall / F1:**
   - `TP = |pred_addrs ∩ gt_addrs|`
   - `Precision = TP / |pred_addrs|`, `Recall = TP / |gt_addrs|`, `F1 = 2PR / (P + R)`
2. **Reset Value Accuracy** (over matched register addresses where `gt.reset_value is not None`):
   - Exact integer equality `int(pred.reset_value, 16) == int(gt.reset_value, 16)`.
3. **Access Mode Accuracy** (over matched register addresses):
   - Exact match on `RO` / `WO` / `RW`.
4. **Bitfield Span `[msb, lsb]` F1** (over matched register addresses where `gt.fields` is non-empty):
   - Compare sets of `(msb, lsb)` tuples per register (exact hardware bit positions independent of field name spelling).

---

## 2. Cascade vs. All-`xhigh` Cost & Accuracy Ablation
Directly targets the **25% Use of Meta AI Tooling** rubric criterion by proving *with real measured API telemetry* why adaptive reasoning effort + triage + prompt caching wins on Muse Ember.

### Experimental Setup
Run **5 representative Tier-1 chips** (`bme280`, `ina219`, `ads1115`, `mpu6050`, `mcp23017`) under two isolated configurations:
- **Baseline (`all_xhigh_no_triage`):**
  - Sends ALL datasheet pages in 8-page chunks directly to extraction with `reasoning.effort = "xhigh"` (no Stage 1 triage, unique prefix salt so no cross-chip cache reuse—or measure with cache separately if preferred; document exact settings cleanly).
  - Run into `work/ablation_baseline/<chip_id>/` with `stage = "ablation_baseline"` in `trace.jsonl`.
- **Treatment (`cascade_cached`):**
  - Full `spec2driver` pipeline (`minimal` triage -> cached `low` extract -> targeted `xhigh` repair only on failures).
  - Reuse the exact numbers from the production run for those 5 chips (zero wasted double-spend!).

### Reported Deltas (`traces/benchmark_report.json`)
- Total input tokens, cached tokens, output tokens, reasoning tokens (Baseline vs Cascade)
- Total USD cost & cost-per-chip (Baseline vs Cascade)
- Cost reduction multiplier (e.g., `4.8x cheaper`)
- End-to-end wall-clock latency (Baseline vs Cascade)
- Register Address F1, Bitfield Span F1, and Gate 1/2 Pass Rate (Baseline vs Cascade)

**Budget Safety:** Estimate baseline cost on 5 chips first; cap ablation baseline spend at `$1.50` max (pick 3–5 medium-length 30–60 page Tier-1 chips so baseline stays around `$0.60–$1.20`).
