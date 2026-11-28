"""Stage 5: Gate 3 ground-truth differential scoring and spend/ablation aggregation (spec 06).

Scoring normalizes register addresses to integers so naming differences never penalize an exact
hardware match. Metrics whose denominator is empty for a chip (e.g. no ground-truth reset values)
are reported as 1.0 for that chip (vacuous) and excluded from the macro average.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from spec2driver.models import (
    Ablation,
    MacroAvg,
    PerChipScore,
    RegisterMapIR,
    SpendSummary,
    TraceRecord,
)


@dataclass(frozen=True)
class ChipScore:
    score: PerChipScore
    reset_denominator: int
    access_denominator: int
    bitfield_denominator: int


def _prf(tp: int, n_pred: int, n_gt: int) -> tuple[float, float, float]:
    precision = tp / n_pred if n_pred else 0.0
    recall = tp / n_gt if n_gt else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    return precision, recall, f1


def _ratio(num: int, den: int) -> float:
    return num / den if den else 1.0


def score_chip(pred: RegisterMapIR, gt: RegisterMapIR) -> ChipScore:
    pred_by_addr = {r.address_int: r for r in pred.registers}
    gt_by_addr = {r.address_int: r for r in gt.registers}
    matched = sorted(set(pred_by_addr) & set(gt_by_addr))
    precision, recall, f1 = _prf(len(matched), len(pred_by_addr), len(gt_by_addr))

    reset_ok = reset_den = 0
    access_ok = 0
    span_tp = span_pred = span_gt = 0
    for addr in matched:
        p, g = pred_by_addr[addr], gt_by_addr[addr]
        if g.reset_value is not None:
            reset_den += 1
            if p.reset_value is not None and int(p.reset_value, 16) == int(g.reset_value, 16):
                reset_ok += 1
        if p.access == g.access:
            access_ok += 1
        if g.fields:
            gt_spans = {(f.msb, f.lsb) for f in g.fields}
            pred_spans = {(f.msb, f.lsb) for f in p.fields}
            span_tp += len(gt_spans & pred_spans)
            span_pred += len(pred_spans)
            span_gt += len(gt_spans)

    bitfield_den = span_pred + span_gt
    _, _, span_f1 = _prf(span_tp, span_pred, span_gt)
    if bitfield_den == 0:
        span_f1 = 1.0

    score = PerChipScore(
        chip_id=gt.chip_id,
        gt_registers=len(gt_by_addr),
        pred_registers=len(pred_by_addr),
        matched_registers=len(matched),
        register_precision=round(precision, 4),
        register_recall=round(recall, 4),
        register_f1=round(f1, 4),
        reset_value_accuracy=round(_ratio(reset_ok, reset_den), 4),
        access_mode_accuracy=round(_ratio(access_ok, len(matched)), 4),
        bitfield_span_f1=round(span_f1, 4),
    )
    return ChipScore(score, reset_den, len(matched), bitfield_den)


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def macro_average(scores: list[ChipScore]) -> MacroAvg:
    return MacroAvg(
        register_precision=_mean([s.score.register_precision for s in scores]),
        register_recall=_mean([s.score.register_recall for s in scores]),
        register_f1=_mean([s.score.register_f1 for s in scores]),
        reset_value_accuracy=_mean([s.score.reset_value_accuracy for s in scores if s.reset_denominator]),
        access_mode_accuracy=_mean([s.score.access_mode_accuracy for s in scores if s.access_denominator]),
        bitfield_span_f1=_mean([s.score.bitfield_span_f1 for s in scores if s.bitfield_denominator]),
    )


def load_ir(path: Path) -> RegisterMapIR:
    return RegisterMapIR.model_validate_json(path.read_text(encoding="utf-8"))


def score_directory(pred_paths: dict[str, Path], ground_truth_dir: Path) -> list[ChipScore]:
    """Score every ground-truth chip that has a prediction. Chips with ground truth but no
    prediction are scored as an empty prediction (precision/recall 0) so missing chips are never hidden."""
    results: list[ChipScore] = []
    for gt_path in sorted(ground_truth_dir.glob("*.json")):
        gt = load_ir(gt_path)
        pred_path = pred_paths.get(gt.chip_id)
        if pred_path is not None and pred_path.is_file():
            results.append(score_chip(load_ir(pred_path), gt))
        else:
            results.append(_missing_prediction(gt))
    return results


def _missing_prediction(gt: RegisterMapIR) -> ChipScore:
    score = PerChipScore(
        chip_id=gt.chip_id,
        gt_registers=len(gt.registers),
        pred_registers=0,
        matched_registers=0,
        register_precision=0.0,
        register_recall=0.0,
        register_f1=0.0,
        reset_value_accuracy=0.0,
        access_mode_accuracy=0.0,
        bitfield_span_f1=0.0,
    )
    return ChipScore(score, 1, 1, 1)


# --------------------------------------------------------------------------- trace aggregation


def read_trace(path: Path) -> list[TraceRecord]:
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(TraceRecord.model_validate_json(line))
    return records


def spend_summary(records: list[TraceRecord], hard_cap_usd: float) -> SpendSummary:
    total_in = sum(r.input_tokens for r in records)
    total_cached = sum(r.cached_tokens for r in records)
    return SpendSummary(
        total_calls=len(records),
        total_input_tokens=total_in,
        total_cached_tokens=total_cached,
        cache_hit_pct=round(100.0 * total_cached / total_in, 2) if total_in else 0.0,
        total_output_tokens=sum(r.output_tokens for r in records),
        total_reasoning_tokens=sum(r.reasoning_tokens for r in records),
        calls_over_200k=sum(1 for r in records if r.input_tokens > 200_000),
        total_cost_usd=round(sum(r.cost_usd for r in records), 6),
        hard_cap_usd=hard_cap_usd,
    )


def cost_for(records: list[TraceRecord], chips: set[str], stages: set[str]) -> float:
    return sum(r.cost_usd for r in records if r.chip_id in chips and r.stage in stages)


def build_ablation(
    *,
    chips: list[str],
    records: list[TraceRecord],
    baseline_scores: list[ChipScore],
    cascade_scores: list[ChipScore],
    baseline_wall_s: float,
    cascade_wall_s: float,
) -> Ablation:
    chip_set = set(chips)
    baseline_cost = cost_for(records, chip_set, {"ablation_baseline"})
    cascade_cost = cost_for(records, chip_set, {"triage", "extract", "repair"})
    base_macro = macro_average([s for s in baseline_scores if s.score.chip_id in chip_set])
    casc_macro = macro_average([s for s in cascade_scores if s.score.chip_id in chip_set])
    return Ablation(
        chips=sorted(chip_set),
        baseline_cost_usd=round(baseline_cost, 6),
        cascade_cost_usd=round(cascade_cost, 6),
        cost_reduction_x=round(baseline_cost / cascade_cost, 2) if cascade_cost > 0 else 0.0,
        baseline_register_f1=base_macro.register_f1,
        cascade_register_f1=casc_macro.register_f1,
        baseline_bitfield_f1=base_macro.bitfield_span_f1,
        cascade_bitfield_f1=casc_macro.bitfield_span_f1,
        baseline_wall_s=round(baseline_wall_s, 2),
        cascade_wall_s=round(cascade_wall_s, 2),
    )


def dump_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------- demo-run exclusion

DEMO_RUNS_FILE = Path("traces") / "demo_runs.json"


def load_demo_windows(root: Path) -> list[tuple[str, str]]:
    """UTC [start, end] windows of `spec2driver run --demo` takes. Demo takes re-pay the demo chips under the
    same chip ids, so per-chip PRODUCTION costs (ablation cascade arm, README per-chip tables) exclude them.
    Total spend always includes every call."""
    path = Path(root) / DEMO_RUNS_FILE
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [(w["start_utc"], w["end_utc"]) for w in data.get("windows", [])]


def record_demo_window(root: Path, start_utc: str, end_utc: str, note: str = "") -> None:
    path = Path(root) / DEMO_RUNS_FILE
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"windows": []}
    data["windows"].append({"start_utc": start_utc, "end_utc": end_utc, "note": note})
    dump_json(path, data)


def production_records(records: list[TraceRecord], windows: list[tuple[str, str]]) -> list[TraceRecord]:
    # ISO-8601 UTC strings with a fixed format compare correctly as strings.
    return [r for r in records if not any(start <= r.timestamp_utc <= end for start, end in windows)]
