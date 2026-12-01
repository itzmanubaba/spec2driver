"""Gate 1a static invariant tests (offline, $0.00)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from spec2driver.invariants import check_ir
from spec2driver.models import RegisterMapIR


def _ir(d: dict[str, Any]) -> RegisterMapIR:
    return RegisterMapIR.model_validate(d)


def _texts(d: dict[str, Any]) -> list[str]:
    return [f.error_text for f in check_ir(_ir(d))]


def test_clean_ir_passes(sample_ir_dict: dict[str, Any]) -> None:
    assert check_ir(_ir(sample_ir_dict)) == []


@pytest.mark.parametrize("chip", ["bme280", "ina219"])
def test_ground_truth_fixtures_pass(repo_root, chip: str) -> None:
    ir = RegisterMapIR.model_validate(json.loads((repo_root / "ground_truth" / f"{chip}.json").read_text()))
    assert check_ir(ir) == []


def test_duplicate_address_and_name(sample_ir_dict: dict[str, Any]) -> None:
    dup = dict(sample_ir_dict["registers"][1], fields=[])
    dup["address"] = "0xD0"
    sample_ir_dict["registers"].append(dup)
    texts = _texts(sample_ir_dict)
    assert any("duplicate register address 0xd0" in t for t in texts)
    assert any("duplicate register name CTRL_MEAS" in t for t in texts)


def test_bitfield_overlap_carries_register_and_page(sample_ir_dict: dict[str, Any]) -> None:
    sample_ir_dict["registers"][1]["fields"][1]["msb"] = 5  # osrs_p 5:2 overlaps osrs_t 7:5
    fails = check_ir(_ir(sample_ir_dict))
    assert len(fails) == 1
    assert fails[0].gate == "gate1a"
    assert fails[0].register_name == "CTRL_MEAS" and fails[0].source_page == 29
    assert "overlap" in fails[0].error_text


def test_field_width_and_order(sample_ir_dict: dict[str, Any]) -> None:
    f = sample_ir_dict["registers"][1]["fields"]
    f[0]["msb"] = 9
    f[2]["lsb"], f[2]["msb"] = 1, 0
    texts = _texts(sample_ir_dict)
    assert any("does not fit width_bits=8" in t for t in texts)
    assert any("lsb=1 > msb=0" in t for t in texts)


def test_reset_overflow(sample_ir_dict: dict[str, Any]) -> None:
    sample_ir_dict["registers"][0]["reset_value"] = "0x160"
    assert any("reset_value 0x160 overflows" in t for t in _texts(sample_ir_dict))


def test_init_writes_ro_and_unknown(sample_ir_dict: dict[str, Any]) -> None:
    sample_ir_dict["init_sequence"] += [
        {"op": "write", "register_address": "0xD0", "value": "0x01", "source_page": 3},
        {"op": "write", "register_address": "0x10", "value": "0x01", "source_page": 4},
        {"op": "write", "register_address": "0xF4", "value": "0x1FF", "source_page": 5},
    ]
    texts = _texts(sample_ir_dict)
    assert any("writes read-only register ID" in t for t in texts)
    assert any("writes unknown register 0x10" in t for t in texts)
    assert any("value 0x1FF overflows" in t for t in texts)


@pytest.mark.parametrize("addrs", [[], ["0x03"], ["0x78"]])
def test_i2c_address_checks(sample_ir_dict: dict[str, Any], addrs: list[str]) -> None:
    sample_ir_dict["bus"]["i2c_addresses"] = addrs
    assert check_ir(_ir(sample_ir_dict))


def test_spi_does_not_need_i2c_address(sample_ir_dict: dict[str, Any]) -> None:
    sample_ir_dict["bus"].update(protocol="spi", i2c_addresses=[], spi_read_mask="0x80")
    assert check_ir(_ir(sample_ir_dict)) == []


def test_address_space_and_chip_id(sample_ir_dict: dict[str, Any]) -> None:
    sample_ir_dict["registers"][1]["address"] = "0x1F4"
    sample_ir_dict["chip_id_check"]["expected_value"] = "0x160"
    texts = _texts(sample_ir_dict)
    assert any("exceeds 8-bit address space" in t for t in texts)
    assert any("chip_id_check expected_value 0x160 overflows" in t for t in texts)
