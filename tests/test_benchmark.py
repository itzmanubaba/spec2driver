from __future__ import annotations

import copy
from typing import Any

import pytest

from spec2driver.benchmark import (
    build_ablation,
    macro_average,
    score_chip,
    score_directory,
    spend_summary,
)
from spec2driver.models import RegisterMapIR, TraceRecord


def _ir(d: dict[str, Any]) -> RegisterMapIR:
    return RegisterMapIR.model_validate(d)


def test_perfect_prediction_scores_one(sample_ir_dict: dict[str, Any]) -> None:
    s = score_chip(_ir(sample_ir_dict), _ir(sample_ir_dict)).score
    assert (s.register_precision, s.register_recall, s.register_f1) == (1.0, 1.0, 1.0)
    assert s.reset_value_accuracy == 1.0 and s.access_mode_accuracy == 1.0 and s.bitfield_span_f1 == 1.0


def test_names_ignored_addresses_case_insensitive(sample_ir_dict: dict[str, Any]) -> None:
    pred = copy.deepcopy(sample_ir_dict)
    pred["registers"][1]["name"] = "CONTROL_MEAS"
    pred["registers"][1]["address"] = "0xf4"
    pred["registers"][1]["fields"][0]["name"] = "temp_os"
    s = score_chip(_ir(pred), _ir(sample_ir_dict)).score
    assert s.register_f1 == 1.0 and s.bitfield_span_f1 == 1.0


def test_missing_and_phantom_registers(sample_ir_dict: dict[str, Any]) -> None:
    pred = copy.deepcopy(sample_ir_dict)
    pred["registers"] = [pred["registers"][0]]
    pred["registers"].append(
        {
            "name": "BOGUS",
            "address": "0x99",
            "width_bits": 8,
            "access": "RW",
            "reset_value": None,
            "source_page": 1,
            "description": "",
            "fields": [],
        }
    )
    s = score_chip(_ir(pred), _ir(sample_ir_dict)).score
    assert s.matched_registers == 1
    assert s.register_precision == 0.5 and s.register_recall == 0.5 and s.register_f1 == 0.5


def test_reset_access_and_span_errors(sample_ir_dict: dict[str, Any]) -> None:
    pred = copy.deepcopy(sample_ir_dict)
    pred["registers"][0]["reset_value"] = "0x61"
    pred["registers"][1]["access"] = "RO"
    pred["registers"][1]["reset_value"] = None
    pred["registers"][1]["fields"] = [
        *pred["registers"][1]["fields"][:2],
        {"name": "mode", "msb": 1, "lsb": 1, "access": "RW", "description": ""},
    ]
    cs = score_chip(_ir(pred), _ir(sample_ir_dict))
    s = cs.score
    assert s.reset_value_accuracy == 0.0
    assert s.access_mode_accuracy == 0.5
    assert s.bitfield_span_f1 == pytest.approx(2 / 3, abs=1e-4)
    assert cs.reset_denominator == 2 and cs.bitfield_denominator == 6


def test_macro_excludes_vacuous_denominators(sample_ir_dict: dict[str, Any]) -> None:
    gt_no_fields = copy.deepcopy(sample_ir_dict)
    for r in gt_no_fields["registers"]:
        r["fields"] = []
    a = score_chip(_ir(sample_ir_dict), _ir(sample_ir_dict))
    pred_bad = copy.deepcopy(gt_no_fields)
    pred_bad["registers"][1]["fields"] = [
        {"name": "x", "msb": 0, "lsb": 0, "access": "RW", "description": ""}
    ]
    b = score_chip(_ir(pred_bad), _ir(gt_no_fields))
    assert b.bitfield_denominator == 0 and b.score.bitfield_span_f1 == 1.0
    macro = macro_average([a, b])
    assert macro.bitfield_span_f1 == 1.0
    assert macro.register_f1 == 1.0


def test_score_directory_counts_missing_predictions(tmp_path, sample_ir_dict: dict[str, Any]) -> None:
    gt_dir = tmp_path / "gt"
    gt_dir.mkdir()
    (gt_dir / "demo_sensor.json").write_text(_ir(sample_ir_dict).model_dump_json())
    other = copy.deepcopy(sample_ir_dict)
    other["chip_id"] = "other_chip"
    (gt_dir / "other_chip.json").write_text(_ir(other).model_dump_json())
    pred = tmp_path / "pred.json"
    pred.write_text(_ir(sample_ir_dict).model_dump_json())
    scores = score_directory({"demo_sensor": pred}, gt_dir)
    by_chip = {s.score.chip_id: s.score for s in scores}
    assert by_chip["demo_sensor"].register_f1 == 1.0
    assert by_chip["other_chip"].register_f1 == 0.0 and by_chip["other_chip"].pred_registers == 0
    assert macro_average(scores).register_f1 == 0.5


def _rec(chip: str, stage: str, inp: int, cached: int, out: int, cost: float) -> TraceRecord:
    return TraceRecord(
        timestamp_utc="2026-11-28T00:00:00Z",
        call_id=f"{chip}-{stage}-{inp}",
        chip_id=chip,
        stage=stage,
        model="muse-ember-1.0",
        reasoning_effort="low",
        ingest_mode="png",
        pages=[1],
        preflight_input_tokens=inp,
        input_tokens=inp,
        cached_tokens=cached,
        output_tokens=out,
        reasoning_tokens=0,
        pricing_tier="standard_le_200k" if inp <= 200_000 else "long_gt_200k",
        cost_usd=cost,
        cumulative_spend_usd=cost,
        latency_ms=1,
        status="ok",
        prompt_preview="",
        response_preview="",
    )


def test_spend_summary_and_ablation(sample_ir_dict: dict[str, Any]) -> None:
    records = [
        _rec("bme280", "triage", 1000, 500, 100, 0.01),
        _rec("bme280", "extract", 3000, 2000, 200, 0.02),
        _rec("bme280", "ablation_baseline", 210_000, 0, 1000, 0.08),
        _rec("ina219", "extract", 1000, 0, 10, 0.5),
    ]
    summary = spend_summary(records, 8.5)
    assert summary.total_calls == 4 and summary.calls_over_200k == 1
    assert summary.cache_hit_pct == pytest.approx(100 * 2500 / 215_000, abs=0.01)
    assert summary.total_cost_usd == pytest.approx(0.61)
    s = score_chip(_ir(sample_ir_dict), _ir(sample_ir_dict))
    abl = build_ablation(
        chips=["bme280"],
        records=records,
        baseline_scores=[s],
        cascade_scores=[s],
        baseline_wall_s=10,
        cascade_wall_s=5,
    )
    assert abl.baseline_cost_usd == pytest.approx(0.08) and abl.cascade_cost_usd == pytest.approx(0.03)
    assert abl.cost_reduction_x == pytest.approx(2.67)


def test_production_records_excludes_demo_windows(tmp_path) -> None:
    from spec2driver.benchmark import load_demo_windows, production_records, record_demo_window

    a = _rec("bme280", "extract", 10, 0, 1, 0.01).model_copy(update={"timestamp_utc": "2026-11-28T10:00:00.000Z"})
    b = _rec("bme280", "extract", 10, 0, 1, 0.02).model_copy(update={"timestamp_utc": "2026-11-28T11:00:30.000Z"})
    record_demo_window(tmp_path, "2026-11-28T11:00:00.000Z", "2026-11-28T11:01:00.000Z", "demo")
    kept = production_records([a, b], load_demo_windows(tmp_path))
    assert [r.cost_usd for r in kept] == [0.01]
    assert load_demo_windows(tmp_path / "none") == []
