from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("render_readme", REPO_ROOT / "scripts" / "render_readme.py")
assert _spec and _spec.loader
rr = importlib.util.module_from_spec(_spec)
sys.modules["render_readme"] = rr
_spec.loader.exec_module(rr)


def _trace(call_id: str, chip: str, stage: str, effort: str, inp: int, cached: int, out: int, cost: float) -> dict:
    return {
        "timestamp_utc": f"2026-11-2{len(call_id) % 9}T12:00:00Z",
        "call_id": call_id,
        "chip_id": chip,
        "stage": stage,
        "model": "muse-ember-1.0",
        "reasoning_effort": effort,
        "ingest_mode": "png",
        "pages": [1],
        "preflight_input_tokens": inp,
        "input_tokens": inp,
        "cached_tokens": cached,
        "output_tokens": out,
        "reasoning_tokens": 10,
        "pricing_tier": "standard_le_200k",
        "cost_usd": cost,
        "cumulative_spend_usd": cost,
        "latency_ms": 100,
        "status": "ok",
        "prompt_preview": "p",
        "response_preview": "r",
    }


TRACE = [
    _trace("t1", "chipa", "triage", "minimal", 10_000, 0, 500, 0.0012),
    _trace("t2", "chipa", "extract", "low", 20_000, 15_000, 2_000, 0.0021),
    _trace("t3", "chipb", "extract", "low", 30_000, 25_000, 1_000, 0.0030),
    _trace("t4", "chipb", "repair", "xhigh", 5_000, 0, 4_000, 0.0500),
    _trace("t5", "chipa", "ablation_baseline", "xhigh", 100_000, 0, 9_000, 0.2000),
]


def _report(ablation: bool = True) -> dict[str, Any]:
    per_chip = {
        "chip_id": "chipa",
        "gt_registers": 10,
        "pred_registers": 9,
        "matched_registers": 8,
        "register_precision": 0.8889,
        "register_recall": 0.8,
        "register_f1": 0.8421,
        "reset_value_accuracy": 0.75,
        "access_mode_accuracy": 1.0,
        "bitfield_span_f1": 0.9,
    }
    return {
        "generated_at_utc": "2026-11-28T12:34:56Z",
        "corpus_summary": {
            "total_chips": 2,
            "total_pdf_pages": 140,
            "kept_pages_after_triage": 21,
            "pages_dropped_pct": 85.0,
            "gate1a_pass_count": 2,
            "gate1b_pass_count": 2,
            "gate2_pass_count": 1,
            "healed_chips_count": 1,
            "failed_chips": ["chipb"],
        },
        "gate3_ground_truth": {
            "macro_avg": {k: v for k, v in per_chip.items() if k not in
                          ("chip_id", "gt_registers", "pred_registers", "matched_registers")},
            "per_chip": [per_chip],
        },
        "ablation": (
            {
                "chips": ["chipa"],
                "baseline_cost_usd": 0.2,
                "cascade_cost_usd": 0.0033,
                "cost_reduction_x": 60.61,
                "baseline_register_f1": 0.81,
                "cascade_register_f1": 0.8421,
                "baseline_bitfield_f1": 0.88,
                "cascade_bitfield_f1": 0.9,
                "baseline_wall_s": 300.5,
                "cascade_wall_s": 45.25,
            }
            if ablation
            else None
        ),
        "spend_summary": {
            "total_calls": 5,
            "total_input_tokens": 165_000,
            "total_cached_tokens": 40_000,
            "cache_hit_pct": 24.24,
            "total_output_tokens": 16_500,
            "total_reasoning_tokens": 50,
            "calls_over_200k": 0,
            "total_cost_usd": 0.2563,
            "hard_cap_usd": 8.5,
        },
    }


def _ir(base: dict, chip: str, n_regs: int) -> dict:
    ir = copy.deepcopy(base)
    ir["chip_id"] = chip
    reg = ir["registers"][0]
    ir["registers"] = []
    for i in range(n_regs):
        r = copy.deepcopy(reg)
        r["name"] = f"R{i}"
        r["address"] = f"0x{i:02X}"
        ir["registers"].append(r)
    return ir


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


@pytest.fixture
def root(tmp_path: Path, sample_ir_dict: dict) -> Path:
    (tmp_path / "docs").mkdir()
    shutil.copy(REPO_ROOT / "docs" / "README.template.md", tmp_path / "docs" / "README.template.md")
    _write(tmp_path / "traces" / "benchmark_report.json", _report())
    _write(tmp_path / "traces" / "trace.jsonl", "\n".join(json.dumps(t) for t in TRACE) + "\n")
    _write(tmp_path / "datasheets" / "manifest.json", {"chips": [{"chip_id": "chipa", "vendor": "Acme Semi"}]})
    _write(tmp_path / "generated_crates" / "chipa" / "ir.json", _ir(sample_ir_dict, "chipa", 7))
    _write(tmp_path / "generated_crates_failed" / "chipb" / "ir.json", _ir(sample_ir_dict, "chipb", 3))
    _write(tmp_path / "work" / "chipa" / "verify_report.json",
           {"chip_id": "chipa", "gate1a_pass": True, "gate1b_pass": True, "gate2_pass": True,
            "repair_attempts": 0, "healed_on_attempt": None})
    _write(tmp_path / "work" / "chipb" / "verify_report.json",
           {"chip_id": "chipb", "gate1a_pass": True, "gate1b_pass": True, "gate2_pass": False,
            "repair_attempts": 2, "healed_on_attempt": None})
    _write(tmp_path / "work" / "chipa" / "triage.json",
           {"chip_id": "chipa", "page_count": 60, "pages": [], "kept_pages": [3, 4, 5, 6, 7, 8, 9, 10, 11]})
    return tmp_path


def _row(text: str, first_cell: str) -> list[str]:
    for line in text.splitlines():
        if line.startswith(f"| {first_cell}"):
            return [c.strip() for c in line.strip("|").split("|")]
    raise AssertionError(f"row {first_cell!r} not found")


def test_full_render_numbers_match_inputs(root: Path) -> None:
    assert rr.main(["--root", str(root)]) == 0
    text = (root / "README.md").read_text(encoding="utf-8")
    assert "{{" not in text
    assert "2 real semiconductor datasheets, 140 PDF pages" in text
    total = sum(t["cost_usd"] for t in TRACE)
    assert f"${total:.4f}" in text  # 0.2563
    assert "2026-11-28T12:34:56Z" in text

    a = _row(text, "`chipa`")
    assert a[1:] == ["Acme Semi", "9/60", "7", "✅", "✅", "✅", "no", "0.0033"]
    b = _row(text, "`chipb` ⚠️ failed")
    assert b[2] == "n/a" and b[3] == "3" and b[6] == "❌" and b[8] == "0.0530"
    assert "`generated_crates_failed/chipb/`" in text

    g = _row(text, "**Macro avg**")
    assert g[6] == "**0.842**"

    st = _row(text, "`extract`")
    assert st[1:5] == ["2", "50,000", "40,000", "80.0"]
    assert st[7] == "0.0051"
    eff = _row(text, "`xhigh`")
    assert eff[1] == "2" and eff[7] == "0.2500"

    abl = _row(text, "Total cost ($)")
    assert abl[1:] == ["0.2000", "0.0033"]
    assert "60.61x" in text

    prod = 0.0012 + 0.0021 + 0.0030 + 0.0500
    assert _row(text, "Production cost per chip ($)")[1] == f"{prod / 2:.4f}"
    assert _row(text, "Production cost per PDF page ($)")[1] == f"{prod / 140:.4f}"
    savings = 40_000 * (0.10 - 0.004) / 1e6
    assert _row(text, "Savings from cache reads ($)")[1] == f"{savings:.4f}"
    assert "40,000 cached input tokens (24.2% hit rate)" in text


def test_render_is_deterministic_and_check_mode(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert rr.main(["--root", str(root), "--check"]) == 1  # README missing → stale
    assert rr.main(["--root", str(root)]) == 0
    first = (root / "README.md").read_text(encoding="utf-8")
    assert rr.main(["--root", str(root), "--check"]) == 0
    assert rr.main(["--root", str(root)]) == 0
    assert (root / "README.md").read_text(encoding="utf-8") == first

    # New trace record → README stale.
    with (root / "traces" / "trace.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_trace("t6", "chipa", "repair", "xhigh", 1000, 0, 100, 0.01)) + "\n")
    assert rr.main(["--root", str(root), "--check"]) == 1
    assert "stale" in capsys.readouterr().err
    # --check never writes.
    assert (root / "README.md").read_text(encoding="utf-8") == first


@pytest.mark.parametrize(
    "victim",
    ["traces/benchmark_report.json", "traces/trace.jsonl"],
)
def test_missing_required_artifact_fails(root: Path, victim: str, capsys: pytest.CaptureFixture[str]) -> None:
    (root / victim).unlink()
    assert rr.main(["--root", str(root)]) == 1
    err = capsys.readouterr().err
    assert "missing" in err and victim in err
    assert not (root / "README.md").exists()


def test_missing_per_chip_results_fails(root: Path) -> None:
    shutil.rmtree(root / "work")
    shutil.rmtree(root / "generated_crates")
    shutil.rmtree(root / "generated_crates_failed")
    with pytest.raises(rr.RenderError, match="per-chip results"):
        rr.render(root)


def test_empty_trace_fails(root: Path) -> None:
    (root / "traces" / "trace.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(rr.RenderError, match="no records"):
        rr.render(root)


def test_invalid_report_fails(root: Path) -> None:
    bad = _report()
    del bad["spend_summary"]
    _write(root / "traces" / "benchmark_report.json", bad)
    with pytest.raises(rr.RenderError, match="invalid artifact"):
        rr.render(root)


def test_allow_missing_renders_na(root: Path) -> None:
    (root / "traces" / "trace.jsonl").unlink()
    assert rr.main(["--root", str(root), "--allow-missing"]) == 0
    text = (root / "README.md").read_text(encoding="utf-8")
    assert "{{" not in text
    assert "140 PDF pages, compiled into `#![no_std]` unit-tested Rust drivers for $n/a" in text
    assert "### Spend by stage\n\nn/a\n" in text
    # Report-derived numbers still come from the real report.
    assert "**0.842**" in text


def test_allow_missing_everything(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    shutil.copy(REPO_ROOT / "docs" / "README.template.md", tmp_path / "docs" / "README.template.md")
    assert rr.main(["--root", str(tmp_path), "--allow-missing"]) == 0
    text = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "{{" not in text
    assert "n/a real semiconductor datasheets, n/a PDF pages" in text


def test_unresolved_placeholder_is_error(root: Path) -> None:
    tpl = root / "docs" / "README.template.md"
    tpl.write_text(tpl.read_text(encoding="utf-8") + "\n{{spend.not_a_real_key}} {{table:bogus}}\n", encoding="utf-8")
    with pytest.raises(rr.RenderError, match=r"spend\.not_a_real_key.*table:bogus"):
        rr.render(root)
    # Even with --allow-missing, unknown keys from present artifacts are errors.
    assert rr.main(["--root", str(root), "--allow-missing"]) == 1
    assert not (root / "README.md").exists()


def test_allow_missing_does_not_mask_unknown_keys_in_missing_namespace_typos(root: Path) -> None:
    tpl = root / "docs" / "README.template.md"
    tpl.write_text("{{nonexistent.key}}\n", encoding="utf-8")
    assert rr.main(["--root", str(root), "--allow-missing"]) == 1


def test_ablation_null_renders_not_yet_run(root: Path) -> None:
    _write(root / "traces" / "benchmark_report.json", _report(ablation=False))
    text = rr.render(root)
    assert "Ablation not yet run" in text
    assert "Total cost ($)" not in text


def test_no_failed_chips_line(root: Path) -> None:
    rep = _report()
    rep["corpus_summary"]["failed_chips"] = []
    _write(root / "traces" / "benchmark_report.json", rep)
    text = rr.render(root)
    assert "None: every chip in the corpus passed" in text
