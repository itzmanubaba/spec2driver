from __future__ import annotations

import json
from pathlib import Path

import pytest

from fakes import FakeEmberClient, make_pdf
from spec2driver import ablation, prompts
from spec2driver.models import RegisterMapIR, TraceRecord, load_schema
from spec2driver.pipeline import ChipJob

BUS = {
    "protocol": "i2c",
    "i2c_addresses": ["0x76"],
    "spi_read_mask": None,
    "address_bits": 8,
    "register_width_bits": 8,
    "byte_order": "big",
}


class StubLedger:
    def __init__(self) -> None:
        self.spent: dict[str, float] = {}

    def spent_by_stage(self) -> dict[str, float]:
        return dict(self.spent)


def chunk_payload(call):
    page = call["pages"][0]
    return {
        "chip_id": "x", "part_number": "x", "vendor": "x", "bus": BUS, "chip_id_check": None,
        "registers": [{
            "name": f"REG_P{page}", "address": f"0x{page:02X}", "width_bits": 8, "access": "RW",
            "reset_value": None, "source_page": page, "description": "d", "fields": [],
        }],
        "init_sequence": [],
    }


def make_job(tmp_path: Path, chip_id: str, pages: int) -> ChipJob:
    pdf = make_pdf(tmp_path / f"{chip_id}.pdf", [f"page {i}" for i in range(1, pages + 1)])
    return ChipJob(chip_id=chip_id, part_number=chip_id.upper(), vendor="V", protocol="i2c", pdf_path=pdf)


# --------------------------------------------------------------------------- planning + prefix


@pytest.mark.parametrize("count,size", [(1, 8), (8, 8), (9, 8), (37, 8), (20, 3), (0, 8)])
def test_chunking_covers_all_pages_exactly_once(count, size):
    plan = ablation.plan_all_pages(count, size)
    flat = [p for c in plan for p in c]
    assert flat == list(range(1, count + 1))
    assert all(1 <= len(c) <= size for c in plan)


def test_salt_differs_across_chips_identical_within_chip():
    a1, a2, b = ablation.salted_prefix("aaa"), ablation.salted_prefix("aaa"), ablation.salted_prefix("bbb")
    assert a1 == a2
    assert a1 != b
    text = a1["content"][0]["text"]
    assert text.startswith("[ablation run aaa]\n")
    assert text.endswith(prompts.extraction_prefix_text())
    assert a1["role"] == "developer"


# --------------------------------------------------------------------------- estimate


async def test_estimate_uses_count_only(tmp_path):
    client = FakeEmberClient(chunk_payload)
    jobs = [make_job(tmp_path, "c1", 20), make_job(tmp_path, "c2", 8)]
    est = await ablation.estimate_baseline(client, jobs, mode="png")
    assert client.calls == [] and client.rejected == []
    assert [c.chunks for c in est.chips] == [3, 1]
    assert [c.page_count for c in est.chips] == [20, 8]
    assert est.chips[0].est_output_tokens == 3 * 6000
    assert est.total_input_tokens == sum(c.input_tokens for c in est.chips)
    expected = (est.total_input_tokens * 0.10 + est.total_est_output_tokens * 0.50) / 1e6
    assert est.total_est_cost_usd == pytest.approx(expected, abs=1e-6)
    # each image page counted by the fake at 1500 tokens
    assert est.chips[0].input_tokens > 20 * 1500


async def test_over_cap_estimate_refuses_with_zero_create_calls(tmp_path):
    client = FakeEmberClient(chunk_payload)
    with pytest.raises(ablation.AblationBudgetError, match="fewer"):
        await ablation.run_baseline(client, [make_job(tmp_path, "c1", 20)], work_dir=tmp_path / "work",
                                    mode="png", ledger=StubLedger(), cap_usd=0.001)
    assert client.calls == []


# --------------------------------------------------------------------------- run


async def test_run_kwargs_exact_and_checkpoint(tmp_path):
    client = FakeEmberClient(chunk_payload)
    work = tmp_path / "work"
    jobs = [make_job(tmp_path, "c1", 12), make_job(tmp_path, "c2", 5)]
    res = await ablation.run_baseline(client, jobs, work_dir=work, mode="png", ledger=StubLedger())
    assert [r.status for r in res.chips] == ["done", "done"]
    assert len(client.calls) == 3
    schema = load_schema("RegisterMapIR")
    for call in client.calls:
        assert call["stage"] == "ablation_baseline"
        assert call["effort"] == "xhigh"
        assert call["max_output_tokens"] == 32768
        assert call["schema_name"] == "RegisterMapIR"
        assert call["json_schema"] == schema
        assert call["ingest_mode"] == "png"
        assert call["input"][0] == ablation.salted_prefix(call["chip_id"])
    assert sorted(p for c in client.calls if c["chip_id"] == "c1" for p in c["pages"]) == list(range(1, 13))
    c1_prefixes = {json.dumps(c["input"][0]) for c in client.calls if c["chip_id"] == "c1"}
    c2_prefixes = {json.dumps(c["input"][0]) for c in client.calls if c["chip_id"] == "c2"}
    assert len(c1_prefixes) == 1 and len(c2_prefixes) == 1 and c1_prefixes != c2_prefixes

    ir = RegisterMapIR.model_validate_json((work / "ablation_baseline/c1/ir_raw.json").read_text())
    assert ir.chip_id == "c1" and {r.address_int for r in ir.registers} == {1, 9}
    timing = json.loads((work / "ablation_baseline/timing.json").read_text())
    assert set(timing["chips"]) == {"c1", "c2"} and "total_wall_s" in timing

    client2 = FakeEmberClient(chunk_payload)
    res2 = await ablation.run_baseline(client2, jobs, work_dir=work, mode="png", ledger=StubLedger())
    assert [r.status for r in res2.chips] == ["skipped_checkpoint"] * 2
    assert client2.calls == []
    timing2 = json.loads((work / "ablation_baseline/timing.json").read_text())
    assert timing2["chips"] == timing["chips"]

    client3 = FakeEmberClient(chunk_payload)
    await ablation.run_baseline(client3, jobs[:1], work_dir=work, mode="png", ledger=StubLedger(), force=True)
    assert len(client3.calls) == 2


async def test_mid_run_cap_stop_records_partial(tmp_path):
    ledger = StubLedger()

    def responder(call):
        ledger.spent["ablation_baseline"] = ledger.spent.get("ablation_baseline", 0.0) + 0.5
        return chunk_payload(call)

    client = FakeEmberClient(responder)
    work = tmp_path / "work"
    res = await ablation.run_baseline(client, [make_job(tmp_path, "c1", 32)], work_dir=work, mode="png",
                                      ledger=ledger, cap_usd=1.0, concurrency=1)
    assert len(client.calls) == 2
    assert res.stopped_for_cap is True
    chip = res.chips[0]
    assert chip.status == "partial" and chip.chunks_done == 2 and chip.chunks_total == 4
    assert not (work / "ablation_baseline/c1/ir_raw.json").exists()
    status = json.loads((work / "ablation_baseline/c1/status.json").read_text())
    assert status["status"] == "partial"
    # resume with more budget re-pays only the missing chunks
    client2 = FakeEmberClient(chunk_payload)
    res2 = await ablation.run_baseline(client2, [make_job(tmp_path, "c1", 32)], work_dir=work, mode="png",
                                       ledger=StubLedger())
    assert len(client2.calls) == 2 and res2.chips[0].status == "done"


async def test_context_budget_error_halves_chunk(tmp_path):
    client = FakeEmberClient(chunk_payload, tokens_per_page=40_000)
    res = await ablation.run_baseline(client, [make_job(tmp_path, "c1", 8)], work_dir=tmp_path / "w",
                                      mode="png", ledger=StubLedger(), cap_usd=1.5)
    assert res.chips[0].status == "done"
    assert client.rejected and all(len(c["pages"]) <= 4 for c in client.calls)
    assert sorted(p for c in client.calls for p in c["pages"]) == list(range(1, 9))


# --------------------------------------------------------------------------- summarize


def trace(chip, stage, cost, *, inp=1000, cached=0, out=100, reasoning=10, effort="low"):
    return TraceRecord(
        timestamp_utc="2026-11-28T00:00:00Z", call_id=f"{chip}-{stage}-{cost}", chip_id=chip, stage=stage,
        model="muse-ember-1.0", reasoning_effort=effort, ingest_mode="png", pages=[1],
        preflight_input_tokens=inp, input_tokens=inp, cached_tokens=cached, output_tokens=out,
        reasoning_tokens=reasoning, pricing_tier="standard_le_200k", cost_usd=cost, cumulative_spend_usd=cost,
        latency_ms=1, status="ok", prompt_preview="", response_preview="",
    )


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_summarize_synthetic_artifacts(tmp_path, sample_ir_dict):
    chip = sample_ir_dict["chip_id"]
    gt_dir = tmp_path / "ground_truth"
    write(gt_dir / f"{chip}.json", sample_ir_dict)
    write(tmp_path / "work/ablation_baseline" / chip / "ir_raw.json", sample_ir_dict)
    worse = dict(sample_ir_dict, registers=sample_ir_dict["registers"][:1])
    write(tmp_path / "generated_crates_failed" / chip / "ir.json", worse)
    write(tmp_path / "work/ablation_baseline/timing.json", {"chips": {chip: {"wall_s": 120.0}}, "total_wall_s": 120})
    write(tmp_path / "work" / chip / "timing.json", {"wall_s": 30.0})
    records = [
        trace(chip, "ablation_baseline", 0.30, effort="xhigh", inp=50_000, out=8000, reasoning=6000),
        trace(chip, "ablation_baseline", 0.18, effort="xhigh", inp=40_000, cached=20_000),
        trace(chip, "triage", 0.02, effort="minimal"),
        trace(chip, "extract", 0.08, cached=600),
        trace("other_chip", "extract", 5.0),
    ]
    abl, extras = ablation.summarize_ablation(root=tmp_path, chips=[chip], trace_records=records,
                                              ground_truth_dir=gt_dir)
    assert abl.cost_reduction_x == 4.8
    assert abl.baseline_cost_usd == pytest.approx(0.48)
    assert abl.cascade_cost_usd == pytest.approx(0.10)
    assert abl.baseline_register_f1 == 1.0
    assert abl.cascade_register_f1 < 1.0
    assert abl.baseline_wall_s == 120.0 and abl.cascade_wall_s == 30.0
    assert extras["tokens"]["baseline"] == {"calls": 2, "input_tokens": 90_000, "cached_tokens": 20_000,
                                            "output_tokens": 8100, "reasoning_tokens": 6010, "cost_usd": 0.48}
    assert extras["tokens"]["cascade"]["calls"] == 2 and extras["tokens"]["cascade"]["cached_tokens"] == 600
    assert extras["ir_paths"]["cascade"][chip].endswith("generated_crates_failed/demo_sensor/ir.json")


def test_summarize_missing_timing_and_ir_notes(tmp_path, sample_ir_dict):
    chip = sample_ir_dict["chip_id"]
    gt_dir = tmp_path / "ground_truth"
    write(gt_dir / f"{chip}.json", sample_ir_dict)
    write(tmp_path / "generated_crates" / chip / "ir.json", sample_ir_dict)
    abl, extras = ablation.summarize_ablation(root=tmp_path, chips=[chip], trace_records=[],
                                              ground_truth_dir=gt_dir)
    assert abl.cascade_wall_s == 0.0 and abl.cost_reduction_x == 0.0
    assert abl.cascade_register_f1 == 1.0 and abl.baseline_register_f1 == 0.0
    assert any("timing.json" in n for n in extras["notes"])
    assert any("no baseline IR" in n for n in extras["notes"])
