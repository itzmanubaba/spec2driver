from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "crosscheck_ground_truth", REPO_ROOT / "scripts" / "crosscheck_ground_truth.py"
)
assert _spec and _spec.loader
crosscheck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(crosscheck)


def _gt() -> dict:
    return {
        "chip_id": "demo",
        "bus": {"i2c_addresses": ["0x76", "0x77"]},
        "chip_id_check": {"register_address": "0xD0", "expected_value": "0x60", "source_page": 1},
        "registers": [
            {"name": "ID", "address": "0xD0"},
            {"name": "CTRL", "address": "0xF4"},
            {"name": "DATA_MSB", "address": "0xF7"},
            {"name": "DATA_LSB", "address": "0xF8"},
            {"name": "STATUS", "address": "0xF3"},
        ],
    }


def _ref() -> dict:
    return {
        "chip_id": "demo",
        "crate": "demo-crate",
        "version": "1.0.0",
        "i2c_addresses": ["0x76"],
        "chip_id_check": {"register": "0xD0", "value": "0x58"},
        "registers": [
            {"name": "ID", "address": "0xD0", "notes": ""},
            {"name": "CTRL", "address": "0xF4", "notes": ""},
            {"name": "DATA", "address": "0xF7", "length": 2, "notes": ""},
            {"name": "RESET", "address": "0xE0", "notes": ""},
        ],
        "bit_masks": [],
    }


def test_compare_reports_all_differences() -> None:
    r = crosscheck.compare(_gt(), _ref())
    assert r["common"] == 3
    assert r["gt_only"] == ["0xF3"]
    assert r["gt_only_covered_by_crate_burst"] == ["0xF8"]
    assert r["crate_only"] == ["0xE0"]
    assert r["chip_id_mismatch"] == {
        "gt": {"register": "0xD0", "value": "0x60"},
        "crate": {"register": "0xD0", "value": "0x58"},
    }
    assert r["i2c_gt_only"] == ["0x77"]
    assert r["i2c_crate_only"] == []


def test_matching_chip_id_and_cli_json(tmp_path: Path, capsys) -> None:
    ref = _ref()
    ref["chip_id_check"]["value"] = "0x60"
    (tmp_path / "crate_refs").mkdir()
    (tmp_path / "demo.json").write_text(json.dumps(_gt()))
    (tmp_path / "crate_refs" / "demo.json").write_text(json.dumps(ref))
    (tmp_path / "unmatched.json").write_text(json.dumps(_gt()))

    assert crosscheck.main(["--gt-dir", str(tmp_path), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["chip_id"] for r in out["results"]] == ["demo"]
    assert out["results"][0]["chip_id_mismatch"] is None

    assert crosscheck.main(["--gt-dir", str(tmp_path)]) == 0
    assert "demo-crate 1.0.0" in capsys.readouterr().out


def test_empty_directory_exits_zero(tmp_path: Path, capsys) -> None:
    assert crosscheck.main(["--gt-dir", str(tmp_path)]) == 0
    assert "No ground_truth" in capsys.readouterr().out
