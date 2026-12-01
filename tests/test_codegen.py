"""Wave 2 codegen + verifier tests. `cargo`-marked tests build real crates ($0.00 API spend)."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from spec2driver import codegen, verifier
from spec2driver.models import RegisterMapIR

pytestmark = []
needs_cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")


def _load(repo_root: Path, chip: str) -> RegisterMapIR:
    return RegisterMapIR.model_validate(json.loads((repo_root / "ground_truth" / f"{chip}.json").read_text()))


def _spi_ir(sample: dict[str, Any]) -> RegisterMapIR:
    """SPI, 16-bit addresses, little-endian, mixed 8/16/32-bit registers, keyword-named field."""
    d = copy.deepcopy(sample)
    d["chip_id"] = "spi_le_demo"
    d["bus"] = {
        "protocol": "spi",
        "i2c_addresses": [],
        "spi_read_mask": "0x80",
        "address_bits": 16,
        "register_width_bits": 16,
        "byte_order": "little",
    }
    d["chip_id_check"] = {"register_address": "0x0100", "expected_value": "0xBEEF", "source_page": 3}
    d["registers"] = [
        {
            "name": "WHO_AM_I",
            "address": "0x0100",
            "width_bits": 16,
            "access": "RO",
            "reset_value": "0xBEEF",
            "source_page": 3,
            "description": "id",
            "fields": [],
        },
        {
            "name": "CTRL",
            "address": "0x0102",
            "width_bits": 16,
            "access": "RW",
            "reset_value": "0x0000",
            "source_page": 4,
            "description": "control",
            "fields": [
                {"name": "type", "msb": 15, "lsb": 12, "access": "RW", "description": "kw"},
                {"name": "raw", "msb": 3, "lsb": 0, "access": "RW", "description": "clash"},
            ],
        },
        {
            "name": "THRESH32",
            "address": "0x0110",
            "width_bits": 32,
            "access": "RW",
            "reset_value": None,
            "source_page": 5,
            "description": "32-bit",
            "fields": [{"name": "level", "msb": 31, "lsb": 0, "access": "RW", "description": "full width"}],
        },
        {
            "name": "CMD",
            "address": "0x0120",
            "width_bits": 8,
            "access": "WO",
            "reset_value": None,
            "source_page": 6,
            "description": "command",
            "fields": [],
        },
        {
            "name": "STATUS",
            "address": "0x0130",
            "width_bits": 8,
            "access": "RO",
            "reset_value": "0x00",
            "source_page": 6,
            "description": "status",
            "fields": [{"name": "ready", "msb": 0, "lsb": 0, "access": "RO", "description": "ready"}],
        },
    ]
    d["init_sequence"] = [
        {"op": "read_expect", "register_address": "0x0100", "value": "0xBEEF", "source_page": 3},
        {"op": "write", "register_address": "0x0120", "value": "0xB6", "source_page": 6},
        {"op": "write", "register_address": "0x0102", "value": "0x1234", "source_page": 4},
    ]
    return RegisterMapIR.model_validate(d)


# --------------------------------------------------------------------------- pure (no cargo)


def test_rust_ident_rules() -> None:
    assert codegen.rust_ident("type") == "type_"
    assert codegen.rust_ident("a--b  c") == "a_b_c"
    assert codegen.rust_ident("3v3_rail") == "r_3v3_rail"
    assert codegen.sanitize_register_name("MOD") == "mod_"
    assert codegen.sanitize_field_name("raw") == "raw_field"
    assert codegen.sanitize_field_name("match") == "match_"


def test_context_wire_bytes(sample_ir_dict: dict[str, Any]) -> None:
    ctx = codegen.build_context(_spi_ir(sample_ir_dict))
    assert ctx["chip_id"]["rd_addr"] == ["0x81", "0x00"]  # read mask OR-ed into MSB address byte
    assert ctx["chip_id"]["bytes"] == ["0xEF", "0xBE"]  # little-endian payload
    write_cmd = ctx["init_steps"][1]
    assert write_cmd["wr_addr"] == ["0x01", "0x20"] and write_cmd["bytes"] == ["0xB6"]
    by_name = {r["name"]: r for r in ctx["registers"]}
    assert by_name["CTRL"]["fields"][0]["mask_lit"] == "0xF000"
    assert not by_name["STATUS"]["fields"][0]["setter"]


def test_render_is_deterministic(repo_root: Path) -> None:
    ir = _load(repo_root, "bme280")
    a, b = codegen.render_crate(ir), codegen.render_crate(ir)
    assert a == b
    lib = a["src/lib.rs"]
    assert "pub fn read_id(" in lib and "pub fn write_id(" not in lib  # RO -> no writer
    assert "pub fn write_reset(" in lib and "pub fn read_reset(" not in lib  # WO -> no reader
    assert "pub const DEFAULT_I2C_ADDR: u8 = 0x76;" in lib


def test_write_workspace(tmp_path: Path) -> None:
    codegen.write_workspace(tmp_path, ["ina219", "bme280", "bme280"])
    text = (tmp_path / "Cargo.toml").read_text()
    assert text.index('"bme280"') < text.index('"ina219"') and text.count('"bme280"') == 1


def test_gate1a_short_circuits_before_cargo(
    sample_ir_dict: dict[str, Any], tmp_path: Path, monkeypatch
) -> None:
    sample_ir_dict["registers"][1]["fields"][1]["msb"] = 6
    called = []
    monkeypatch.setattr(verifier, "run_cargo", lambda *a, **k: called.append(1))
    rep = verifier.verify_chip("demo_sensor", RegisterMapIR.model_validate(sample_ir_dict), tmp_path / "c")
    assert not rep.gate1a_pass and not rep.all_passed and called == []
    assert rep.failures[0].register_name == "CTRL_MEAS"


def test_failure_parsers_map_registers(repo_root: Path) -> None:
    ir = _load(repo_root, "bme280")
    out = (
        "running 2 tests\ntest test_rw_register_roundtrip_ctrl_meas ... FAILED\n"
        "test test_chip_id_handshake ... FAILED\n\nfailures:\n\n"
        "---- test_rw_register_roundtrip_ctrl_meas stdout ----\nthread 'x' panicked at tests/bus_sim.rs:9:5:\n"
        "assertion failed\n\n---- test_chip_id_handshake stdout ----\nboom\n\nfailures:\n"
    )
    res = verifier.CargoResult(101, out, "")
    fails = verifier._cargo_failures("gate2", res, ir, verifier._register_lookup(ir))
    got = {(f.register_name, f.source_page) for f in fails}
    assert got == {("CTRL_MEAS", 29), ("ID", 27)}
    assert all(f.gate == "gate2" for f in fails)

    diag = {
        "reason": "compiler-message",
        "message": {"level": "error", "rendered": "error: in `CtrlMeasBits` ..."},
    }
    res = verifier.CargoResult(101, json.dumps(diag) + "\n", "")
    f = verifier._cargo_failures("gate1b", res, ir, verifier._register_lookup(ir))[0]
    assert (f.gate, f.register_name) == ("gate1b", "CTRL_MEAS")


# --------------------------------------------------------------------------- real cargo


@needs_cargo
@pytest.mark.cargo
@pytest.mark.parametrize("chip", ["bme280", "ina219"])
def test_ground_truth_crates_pass_all_gates(repo_root: Path, tmp_path: Path, chip: str) -> None:
    ir = _load(repo_root, chip)
    rep = verifier.verify_chip(
        chip, ir, tmp_path / chip, cargo_target_dir=repo_root / "work" / "cargo_target"
    )
    assert rep.all_passed, rep.failures
    assert (tmp_path / chip / "tests" / "bus_sim.rs").is_file()


@needs_cargo
@pytest.mark.cargo
def test_spi_16bit_little_endian_crate_passes(
    repo_root: Path, tmp_path: Path, sample_ir_dict: dict[str, Any]
) -> None:
    ir = _spi_ir(sample_ir_dict)
    rep = verifier.verify_chip(
        ir.chip_id, ir, tmp_path / "c", cargo_target_dir=repo_root / "work" / "cargo_target"
    )
    assert rep.all_passed, rep.failures


@needs_cargo
@pytest.mark.cargo
def test_broken_template_output_is_reported_as_gate1b(
    repo_root: Path, tmp_path: Path, sample_ir_dict: dict[str, Any], monkeypatch
) -> None:
    ir = RegisterMapIR.model_validate(sample_ir_dict)
    real = codegen.render_crate

    def broken(ir_: RegisterMapIR) -> dict[str, str]:
        files = real(ir_)
        files["src/regs.rs"] = files["src/regs.rs"].replace(
            "pub struct CtrlMeasBits(pub u8);", "pub struct CtrlMeasBits(pub u8)"
        )
        return files

    monkeypatch.setattr(codegen, "render_crate", broken)
    rep = verifier.verify_chip(
        ir.chip_id, ir, tmp_path / "c", cargo_target_dir=repo_root / "work" / "cargo_target"
    )
    assert rep.gate1a_pass and not rep.gate1b_pass and not rep.gate2_pass
    assert rep.failures and rep.failures[0].gate == "gate1b"
