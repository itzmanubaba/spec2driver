"""Offline CLI tests (Typer CliRunner). No network, no API key, no cargo."""

from __future__ import annotations

import copy
import json
import socket
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from rich.console import Console
from typer.testing import CliRunner

from spec2driver import cli
from spec2driver.cli import app, parse_cargo_test_output
from spec2driver.dashboard import COLUMNS, Dashboard, tokens_saved_usd
from spec2driver.pipeline import PipelineEvent

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMANDS = ("smoke", "run", "verify", "bench", "ablation", "budget", "demo-reset")


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def tmp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("MODEL_API_KEY", "MUSE_API_KEY", "SPEC2DRIVER_HARD_CAP_USD", "SPEC2DRIVER_INGEST_MODE",
                "CARGO_TARGET_DIR", "SPEC2DRIVER_ROOT"):
        monkeypatch.delenv(var, raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    return root


def _invoke(runner: CliRunner, root: Path, *args: str) -> Any:
    return runner.invoke(app, ["--root", str(root), *args])


def _trace_line(sample: dict[str, Any], **over: Any) -> str:
    rec = copy.deepcopy(sample)
    rec.update(over)
    return json.dumps(rec)


# --------------------------------------------------------------------------- help


def test_help_lists_all_commands(runner: CliRunner) -> None:
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0, res.output
    for cmd in COMMANDS:
        assert cmd in res.output


def test_ablation_without_key_refuses(runner: CliRunner, tmp_root: Path, monkeypatch) -> None:
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.delenv("MUSE_API_KEY", raising=False)
    res = _invoke(runner, tmp_root, "ablation", "--estimate-only")
    assert res.exit_code != 0
    assert "MODEL_API_KEY" in res.output


# --------------------------------------------------------------------------- budget


def test_budget_empty_trace(runner: CliRunner, tmp_root: Path) -> None:
    res = _invoke(runner, tmp_root, "budget", "--json")
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["calls"] == 0
    assert data["total_cost_usd"] == 0
    assert data["remaining_under_cap_usd"] == pytest.approx(8.50)
    assert data["remaining_under_limit_usd"] == pytest.approx(10.00)
    assert data["calls_over_200k"] == 0
    human = _invoke(runner, tmp_root, "budget")
    assert human.exit_code == 0, human.output
    assert "$0.0000" in human.output


def test_budget_synthetic_trace(runner: CliRunner, tmp_root: Path, sample_samples: dict[str, Any]) -> None:
    rec = sample_samples["TraceRecord"]
    traces = tmp_root / "traces"
    traces.mkdir()
    lines = [
        _trace_line(rec, call_id="a", stage="triage", reasoning_effort="minimal", input_tokens=10_000,
                    cached_tokens=0, output_tokens=500, cost_usd=0.25, cumulative_spend_usd=0.25),
        _trace_line(rec, call_id="b", stage="extract", input_tokens=20_000, cached_tokens=15_000,
                    output_tokens=1_000, cost_usd=0.50, cumulative_spend_usd=0.75),
        _trace_line(rec, call_id="c", stage="repair", reasoning_effort="xhigh", input_tokens=5_000,
                    cached_tokens=1_000, output_tokens=2_000, cost_usd=1.00, cumulative_spend_usd=1.75),
    ]
    (traces / "trace.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    res = _invoke(runner, tmp_root, "budget", "--json")
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["calls"] == 3
    assert data["total_cost_usd"] == pytest.approx(1.75)
    assert data["remaining_under_cap_usd"] == pytest.approx(6.75)
    assert data["remaining_under_limit_usd"] == pytest.approx(8.25)
    assert data["input_tokens"] == 35_000
    assert data["cached_tokens"] == 16_000
    assert data["uncached_input_tokens"] == 19_000
    assert data["by_stage"] == {"extract": pytest.approx(0.5), "repair": pytest.approx(1.0),
                                "triage": pytest.approx(0.25)}
    assert data["calls_over_200k"] == 0

    human = _invoke(runner, tmp_root, "budget")
    assert human.exit_code == 0, human.output
    for needle in ("$1.7500", "$6.7500", "$8.2500", "triage", "extract", "repair", "ablation_baseline"):
        assert needle in human.output


def test_budget_flags_calls_over_200k(runner: CliRunner, tmp_root: Path, sample_samples: dict[str, Any]) -> None:
    rec = sample_samples["TraceRecord"]
    (tmp_root / "traces").mkdir()
    (tmp_root / "traces" / "trace.jsonl").write_text(
        _trace_line(rec, input_tokens=210_000, pricing_tier="long_gt_200k") + "\n", encoding="utf-8")
    res = _invoke(runner, tmp_root, "budget", "--json")
    assert res.exit_code == 1
    assert json.loads(res.stdout)["calls_over_200k"] == 1


# --------------------------------------------------------------------------- demo-reset


def test_demo_reset_only_removes_demo_output(runner: CliRunner, tmp_root: Path) -> None:
    demo = tmp_root / "demo_output"
    (demo / "work" / "bme280").mkdir(parents=True)
    (demo / "work" / "bme280" / "triage.json").write_text("{}", encoding="utf-8")
    (demo / "generated_crates" / "bme280").mkdir(parents=True)
    decoys = [
        tmp_root / "generated_crates" / "bme280" / "Cargo.toml",
        tmp_root / "traces" / "trace.jsonl",
        tmp_root / "traces" / "ledger.db",
        tmp_root / "work" / "bme280" / "triage.json",
    ]
    for p in decoys:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("keep", encoding="utf-8")

    dry = _invoke(runner, tmp_root, "demo-reset", "--dry-run")
    assert dry.exit_code == 0, dry.output
    assert demo.exists()

    res = _invoke(runner, tmp_root, "demo-reset")
    assert res.exit_code == 0, res.output
    assert not demo.exists()
    for p in decoys:
        assert p.read_text(encoding="utf-8") == "keep"

    again = _invoke(runner, tmp_root, "demo-reset")
    assert again.exit_code == 0
    assert "nothing to delete" in again.output


def test_reset_demo_importable(tmp_root: Path) -> None:
    mod = cli._load_demo_reset_module(tmp_root)
    (tmp_root / "demo_output").mkdir()
    assert mod.reset_demo(tmp_root, dry_run=True) == [(tmp_root / "demo_output").resolve()]
    assert (tmp_root / "demo_output").exists()
    assert mod.reset_demo(tmp_root) == [(tmp_root / "demo_output").resolve()]
    assert not (tmp_root / "demo_output").exists()


# --------------------------------------------------------------------------- run without key


@pytest.mark.parametrize("cmd", [["run", "--demo"], ["smoke", "--chip", "bme280"]])
def test_live_commands_without_key_exit_nonzero(
    runner: CliRunner, tmp_root: Path, monkeypatch: pytest.MonkeyPatch, cmd: list[str]
) -> None:
    def no_network(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    import spec2driver.ember_client as ec

    def no_client(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("EmberClient constructed without an API key")

    monkeypatch.setattr(ec, "EmberClient", no_client)
    res = _invoke(runner, tmp_root, *cmd)
    assert res.exit_code != 0
    assert "MODEL_API_KEY" in res.output
    assert not (tmp_root / "traces").exists()
    assert not (tmp_root / "demo_output").exists()


# --------------------------------------------------------------------------- manifest selection


def test_select_chips_skips_bad_entries(tmp_root: Path) -> None:
    pdfs = tmp_root / "datasheets" / "pdfs"
    pdfs.mkdir(parents=True)
    (pdfs / "bme280.pdf").write_bytes(b"%PDF-1.4")
    (pdfs / "ina219.pdf").write_bytes(b"%PDF-1.4")
    entries = [
        {"chip_id": "bme280", "part_number": "BME280", "vendor": "Bosch", "protocol": "i2c", "demo": True,
         "status": "ok"},
        {"chip_id": "ina219", "part_number": "INA219", "vendor": "TI", "protocol": "i2c", "demo": True,
         "status": "fetch_failed"},
        {"chip_id": "ads1115", "part_number": "ADS1115", "vendor": "TI", "protocol": "i2c", "demo": True,
         "status": "ok"},
        {"chip_id": "bmp280", "part_number": "BMP280", "vendor": "Bosch", "protocol": "i2c", "demo": False,
         "status": "ok", "pdf_path": "datasheets/pdfs/bme280.pdf"},
    ]
    sel = cli.select_chips(tmp_root, entries, demo=True)
    assert [j.chip_id for j in sel.jobs] == ["bme280"]
    assert {c for c, _ in sel.skipped} == {"ina219", "ads1115"}
    full = cli.select_chips(tmp_root, entries, chips=["bmp280", "nope"])
    assert [j.chip_id for j in full.jobs] == ["bmp280"]
    assert full.jobs[0].pdf_path == tmp_root / "datasheets/pdfs/bme280.pdf"
    assert ("nope", "not in manifest") in full.skipped


# --------------------------------------------------------------------------- bench


def test_bench_writes_schema_valid_report(
    runner: CliRunner, tmp_root: Path, sample_ir_dict: dict[str, Any], sample_samples: dict[str, Any]
) -> None:
    gt = copy.deepcopy(sample_ir_dict)
    gt["chip_id"] = "bme280"
    (tmp_root / "ground_truth").mkdir()
    (tmp_root / "ground_truth" / "bme280.json").write_text(json.dumps(gt), encoding="utf-8")

    pred = copy.deepcopy(gt)
    pred["registers"] = pred["registers"][:1]  # 1 of 2 registers -> recall 0.5
    crate = tmp_root / "generated_crates" / "bme280"
    crate.mkdir(parents=True)
    (crate / "ir.json").write_text(json.dumps(pred), encoding="utf-8")

    work = tmp_root / "work" / "bme280"
    work.mkdir(parents=True)
    (work / "triage.json").write_text(json.dumps({
        "chip_id": "bme280", "page_count": 60,
        "pages": [{"page_number": 27, "tags": ["register_map"], "reason": "map"}],
        "kept_pages": [27, 28, 29],
    }), encoding="utf-8")
    (work / "verify_report.json").write_text(json.dumps({
        "chip_id": "bme280", "gate1a_pass": True, "gate1b_pass": True, "gate2_pass": True,
        "repair_attempts": 1, "healed_on_attempt": 1, "failures": [],
    }), encoding="utf-8")

    traces = tmp_root / "traces"
    traces.mkdir()
    (traces / "trace.jsonl").write_text(_trace_line(sample_samples["TraceRecord"]) + "\n", encoding="utf-8")
    ablation = {"chips": ["bme280"], "baseline_cost_usd": 1.0, "cascade_cost_usd": 0.2, "cost_reduction_x": 5.0,
                "baseline_register_f1": 0.9, "cascade_register_f1": 0.95, "baseline_bitfield_f1": 0.8,
                "cascade_bitfield_f1": 0.85, "baseline_wall_s": 100.0, "cascade_wall_s": 30.0}
    (traces / "benchmark_report.json").write_text(json.dumps({"ablation": ablation}), encoding="utf-8")

    res = _invoke(runner, tmp_root, "bench")
    assert res.exit_code == 0, res.output
    assert "bme280" in res.output

    report = json.loads((traces / "benchmark_report.json").read_text(encoding="utf-8"))
    schema = json.loads((REPO_ROOT / "schemas" / "benchmark_report.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(report, schema)
    chip = report["gate3_ground_truth"]["per_chip"][0]
    assert chip["chip_id"] == "bme280"
    assert chip["register_precision"] == 1.0
    assert chip["register_recall"] == 0.5
    cs = report["corpus_summary"]
    assert cs["total_chips"] == 1
    assert cs["total_pdf_pages"] == 60
    assert cs["kept_pages_after_triage"] == 3
    assert cs["pages_dropped_pct"] == 95.0
    assert cs["healed_chips_count"] == 1
    assert cs["failed_chips"] == []
    assert report["ablation"] == ablation  # preserved
    assert report["spend_summary"]["total_calls"] == 1
    assert report["spend_summary"]["hard_cap_usd"] == 8.5
    assert not list(traces.glob("*.tmp"))


def test_bench_without_ground_truth_fails(runner: CliRunner, tmp_root: Path) -> None:
    res = _invoke(runner, tmp_root, "bench")
    assert res.exit_code != 0
    assert "ground truth" in res.output


# --------------------------------------------------------------------------- verify output parsing

CARGO_OUTPUT = """\
     Running unittests src/lib.rs (/t/debug/deps/aa-64240e36d9ffb262)
test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
     Running tests/bus_sim.rs (/t/debug/deps/bus_sim-a9035b33b8cefa5e)
test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
     Running unittests src/lib.rs (/t/debug/deps/bb-83e8ad641954428d)
test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
     Running tests/bus_sim.rs (/t/debug/deps/bus_sim-d81a65491c88f1f3)
test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
error: test failed, to rerun pass `-p bb --test bus_sim`
   Doc-tests aa
test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
error: could not compile `cc` (lib test) due to 1 previous error
error: 1 target failed:
    `-p bb --test bus_sim`
"""


def test_parse_cargo_test_output() -> None:
    res = parse_cargo_test_output(CARGO_OUTPUT, ["aa", "bb", "cc", "dd"])
    assert res["aa"].status == "PASS" and res["aa"].passed_tests == 5
    assert res["bb"].status == "FAIL" and res["bb"].failed_tests == 1
    assert "tests/bus_sim.rs" in res["bb"].failed_targets
    assert res["cc"].status == "COMPILE ERROR"
    assert res["dd"].status == "NOT RUN"


def test_verify_missing_workspace(runner: CliRunner, tmp_root: Path) -> None:
    res = _invoke(runner, tmp_root, "verify", "--workspace", "generated_crates")
    assert res.exit_code != 0
    assert "Cargo.toml" in res.output


# --------------------------------------------------------------------------- dashboard


def _event(chip: str, stage: str, **kw: Any) -> PipelineEvent:
    base: dict[str, Any] = {"effort": None, "pages_kept": None, "pages_total": None, "gate1a": None,
                            "gate1b": None, "gate2": None, "retries": 0, "cost_usd": 0.0, "error": None}
    base.update(kw)
    return PipelineEvent(chip_id=chip, stage=stage, **base)  # type: ignore[arg-type]


def test_dashboard_renders_without_tty() -> None:
    clock = iter([0.0, 12.5, 12.5, 12.5, 12.5])
    dash = Dashboard(hard_cap_usd=8.5, clock=lambda: next(clock, 12.5))
    dash.update(_event("bme280", "triage", effort="minimal"))
    dash.update(_event("bme280", "repair", effort="xhigh", pages_kept=12, pages_total=60, gate1a=True,
                       gate1b=False, gate2=None, retries=1, cost_usd=0.0123))
    dash.update(_event("bme280", "done", pages_kept=12, pages_total=60, gate1a=True, gate1b=True, gate2=True,
                       retries=1, cost_usd=0.0456))
    dash.update(_event("ina219", "failed", gate1a=False, error="boom"))
    dash.update(_event("ads1115", "extract", effort="low", pages_kept=8, pages_total=40))
    dash.set_spend({"total_cost_usd": 0.123456, "cache_hit_pct": 72.5, "cached_tokens": 1_000_000, "calls": 7,
                    "hard_cap_usd": 8.5})
    dash.finish()

    console = Console(record=True, width=200, force_terminal=False, color_system=None)
    console.print(dash)
    out = console.export_text()
    for col in COLUMNS:
        assert col in out
    for needle in ("muse-ember-1.0", "$8.50", "$0.1235", "72.5%", "12/60", "✓", "✗", "…", "0.0456",
                   "(healed)", "Passed 1", "Healed 1", "Failed 1", "12.5s"):
        assert needle in out, needle
    assert dash.counts() == {"passed": 1, "healed": 1, "failed": 1, "running": 1, "total": 3}


def test_tokens_saved_formula() -> None:
    assert tokens_saved_usd(1_000_000) == pytest.approx(0.096)
    assert tokens_saved_usd(0) == 0.0


def test_demo_and_production_use_separate_cargo_targets(tmp_path: Path) -> None:
    from spec2driver.cli import cargo_target_for
    from spec2driver.config import load_settings

    settings = load_settings(tmp_path)
    prod = cargo_target_for(settings, settings.generated_crates_dir)
    demo = cargo_target_for(settings, tmp_path / "demo_output" / "generated_crates")
    assert prod == settings.cargo_target_dir
    assert demo == tmp_path / "demo_output" / "cargo_target" and demo != prod
