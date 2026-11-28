from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest

from spec2driver.invariants import check_ir
from spec2driver.models import RegisterMapIR

Mutator = Callable[[dict[str, Any]], None]


def _reg(name: str, addr: str, access: str = "RW", width: int = 8, reset: str | None = "0x00",
         fields: list[dict[str, Any]] | None = None, page: int = 5) -> dict[str, Any]:
    return {"name": name, "address": addr, "width_bits": width, "access": access, "reset_value": reset,
            "source_page": page, "description": name.lower(), "fields": fields or []}


def _fld(name: str, msb: int, lsb: int, access: str = "RW") -> dict[str, Any]:
    return {"name": name, "msb": msb, "lsb": lsb, "access": access, "description": name}


def _base() -> dict[str, Any]:
    return {
        "chip_id": "demo",
        "part_number": "DEMO",
        "vendor": "Example",
        "bus": {"protocol": "i2c", "i2c_addresses": ["0x76"], "spi_read_mask": None, "address_bits": 8,
                "register_width_bits": 8, "byte_order": "big"},
        "chip_id_check": {"register_address": "0xD0", "expected_value": "0x60", "source_page": 4},
        "registers": [
            _reg("ID", "0xD0", "RO", reset="0x60", page=4, fields=[_fld("chip_id", 7, 0, "RO")]),
            _reg("CTRL", "0xF4", fields=[_fld("osrs", 7, 5), _fld("mode", 1, 0)], page=6),
            _reg("CMD", "0xE0", "WO", fields=[_fld("cmd", 7, 0, "WO")], page=7),
            _reg("DATA", "0x10", "RO", width=16, reset="0x8000", page=8),
        ],
        "init_sequence": [
            {"op": "read_expect", "register_address": "0xD0", "value": "0x60", "source_page": 4},
            {"op": "write", "register_address": "0xF4", "value": "0x27", "source_page": 6},
        ],
    }


def _codes(data: dict[str, Any]) -> list[str]:
    ir = RegisterMapIR.model_validate(data)
    return [f.error_text.split("]")[0].lstrip("[") for f in check_ir(ir)]


def _mutated(mut: Mutator) -> dict[str, Any]:
    data = copy.deepcopy(_base())
    mut(data)
    return data


def _regs(d: dict[str, Any]) -> list[dict[str, Any]]:
    regs: list[dict[str, Any]] = d["registers"]
    return regs


def test_base_ir_is_clean() -> None:
    assert _codes(_base()) == []


@pytest.mark.parametrize("chip", ["bme280", "ina219"])
def test_ground_truth_passes(repo_root, chip: str) -> None:
    data = json.loads((repo_root / "ground_truth" / f"{chip}.json").read_text(encoding="utf-8"))
    ir = RegisterMapIR.model_validate(data)
    assert check_ir(ir) == []


# (code, violating mutation, a nearby legal mutation that must NOT trigger the code)
CASES: list[tuple[str, Mutator, Mutator]] = [
    ("duplicate_address",
     lambda d: _regs(d).append(_reg("CTRL2", "0xF4")),
     lambda d: _regs(d).append(_reg("CTRL2", "0xF5"))),
    ("duplicate_name",
     lambda d: _regs(d).append(_reg("CTRL", "0xF5")),
     lambda d: _regs(d).append(_reg("CTRL_B", "0xF5"))),
    ("duplicate_field",
     lambda d: _regs(d)[1]["fields"].append(_fld("mode", 3, 3)),
     lambda d: _regs(d)[1]["fields"].append(_fld("mode_b", 3, 3))),
    ("field_overlap",
     lambda d: _regs(d)[1]["fields"].append(_fld("extra", 5, 4)),
     lambda d: _regs(d)[1]["fields"].append(_fld("extra", 4, 2))),
    ("lsb_gt_msb",
     lambda d: _regs(d)[1]["fields"].append(_fld("bad", 2, 3)),
     lambda d: _regs(d)[1]["fields"].append(_fld("ok", 3, 2))),
    ("field_width_overflow",
     lambda d: _regs(d)[1]["fields"].append(_fld("wide", 8, 8)),
     lambda d: _regs(d)[3]["fields"].append(_fld("wide", 15, 8, "RO"))),
    ("field_access_mismatch",
     lambda d: _regs(d)[0]["fields"].append(_fld("trim", 7, 7, "RW")) or _regs(d)[0]["fields"].pop(0),
     lambda d: _regs(d)[1]["fields"].append(_fld("busy", 4, 4, "RO"))),
    ("field_access_mismatch",
     lambda d: _regs(d)[2]["fields"].__setitem__(0, _fld("cmd", 7, 0, "RO")),
     lambda d: _regs(d)[2]["fields"].__setitem__(0, _fld("cmd", 7, 0, "WO"))),
    ("reset_overflow",
     lambda d: _regs(d)[1].__setitem__("reset_value", "0x100"),
     lambda d: _regs(d)[1].__setitem__("reset_value", "0xFF")),
    ("address_overflow",
     lambda d: _regs(d).append(_reg("FAR", "0x100")),
     lambda d: (d["bus"].__setitem__("address_bits", 16), _regs(d).append(_reg("FAR", "0x100")))),
    ("chip_id_register_missing",
     lambda d: d["chip_id_check"].__setitem__("register_address", "0xD1"),
     lambda d: d.__setitem__("chip_id_check", None)),
    ("chip_id_value_overflow",
     lambda d: d["chip_id_check"].__setitem__("expected_value", "0x160"),
     lambda d: d["chip_id_check"].__setitem__("expected_value", "0x61")),
    ("chip_id_register_write_only",
     lambda d: d["chip_id_check"].__setitem__("register_address", "0xE0"),
     lambda d: d["chip_id_check"].__setitem__("register_address", "0xF4")),
    ("init_unknown_register",
     lambda d: d["init_sequence"].append({"op": "write", "register_address": "0x99", "value": "0x01",
                                          "source_page": 9}),
     lambda d: d["init_sequence"].append({"op": "write", "register_address": "0xE0", "value": "0xB6",
                                          "source_page": 9})),
    ("init_write_read_only",
     lambda d: d["init_sequence"].append({"op": "write", "register_address": "0xD0", "value": "0x01",
                                          "source_page": 4}),
     lambda d: d["init_sequence"].append({"op": "read_expect", "register_address": "0xD0", "value": "0x60",
                                          "source_page": 4})),
    ("init_read_write_only",
     lambda d: d["init_sequence"].append({"op": "read_expect", "register_address": "0xE0", "value": "0x00",
                                          "source_page": 7}),
     lambda d: d["init_sequence"].append({"op": "write", "register_address": "0xE0", "value": "0x00",
                                          "source_page": 7})),
    ("init_value_overflow",
     lambda d: d["init_sequence"].append({"op": "write", "register_address": "0xF4", "value": "0x1FF",
                                          "source_page": 6}),
     lambda d: d["init_sequence"].append({"op": "write", "register_address": "0xF4", "value": "0xFF",
                                          "source_page": 6})),
    ("i2c_no_address",
     lambda d: d["bus"].__setitem__("i2c_addresses", []),
     lambda d: d["bus"].__setitem__("i2c_addresses", ["0x08"])),
    ("i2c_address_invalid",
     lambda d: d["bus"].__setitem__("i2c_addresses", ["0x76", "0x78"]),
     lambda d: d["bus"].__setitem__("i2c_addresses", ["0x76", "0x77"])),
    ("i2c_address_invalid",
     lambda d: d["bus"].__setitem__("i2c_addresses", ["0x07"]),
     lambda d: d["bus"].__setitem__("i2c_addresses", ["0x08"])),
    ("i2c_address_duplicate",
     lambda d: d["bus"].__setitem__("i2c_addresses", ["0x76", "0x76"]),
     lambda d: d["bus"].__setitem__("i2c_addresses", ["0x76", "0x77"])),
    ("spi_read_mask_zero",
     lambda d: d["bus"].update(protocol="spi", i2c_addresses=[], spi_read_mask="0x00"),
     lambda d: d["bus"].update(protocol="spi", i2c_addresses=[], spi_read_mask="0x80")),
    ("spi_address_alias",
     lambda d: (d["bus"].update(protocol="spi", i2c_addresses=[], spi_read_mask="0x80"),
                _regs(d).append(_reg("ALIAS", "0x74"))),
     lambda d: (d["bus"].update(protocol="spi", i2c_addresses=[], spi_read_mask="0x80"),
                _regs(d).append(_reg("OTHER", "0x75")))),
    ("spi_address_alias",
     lambda d: (d["bus"].update(protocol="spi", i2c_addresses=[], spi_read_mask=None, address_bits=16),
                _regs(d).append(_reg("ALIAS", "0x80F4"))),
     lambda d: (d["bus"].update(protocol="spi", i2c_addresses=[], spi_read_mask=None, address_bits=16),
                _regs(d).append(_reg("OTHER", "0x00F5")))),
]


@pytest.mark.parametrize(("code", "bad", "good"), CASES, ids=[f"{c[0]}-{i}" for i, c in enumerate(CASES)])
def test_invariant_positive_and_negative(code: str, bad: Mutator, good: Mutator) -> None:
    assert code in _codes(_mutated(bad))
    good_codes = _codes(_mutated(good))
    assert code not in good_codes
    assert good_codes == []


def test_failures_carry_register_and_page() -> None:
    data = _mutated(lambda d: _regs(d)[1]["fields"].append(_fld("extra", 5, 4)))
    (failure,) = check_ir(RegisterMapIR.model_validate(data))
    assert failure.gate == "gate1a"
    assert failure.register_name == "CTRL"
    assert failure.source_page == 6

    data = _mutated(lambda d: d["init_sequence"].append(
        {"op": "write", "register_address": "0xD0", "value": "0x01", "source_page": 11}))
    (failure,) = check_ir(RegisterMapIR.model_validate(data))
    assert (failure.register_name, failure.source_page) == ("ID", 11)

    data = _mutated(lambda d: d["chip_id_check"].__setitem__("register_address", "0xD1"))
    (failure,) = check_ir(RegisterMapIR.model_validate(data))
    assert failure.register_name is None and failure.source_page == 4


def test_multiple_violations_are_all_reported() -> None:
    def mut(d: dict[str, Any]) -> None:
        _regs(d).append(_reg("CTRL", "0xF4", reset="0x1FF"))
        d["bus"]["i2c_addresses"] = []

    codes = _codes(_mutated(mut))
    for code in ("duplicate_address", "duplicate_name", "reset_overflow", "i2c_no_address"):
        assert code in codes


def test_spi_bit7_addresses_are_legal_without_alias() -> None:
    # BME280-style SPI: datasheet addresses have bit 7 set; the R/W flag replaces it on the wire.
    data = _mutated(lambda d: d["bus"].update(protocol="spi", i2c_addresses=[], spi_read_mask="0x80"))
    assert _codes(data) == []
