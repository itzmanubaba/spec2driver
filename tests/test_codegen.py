from __future__ import annotations

import asyncio
import copy
import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from spec2driver import codegen, verifier
from spec2driver.codegen import (
    generate_crate,
    pascal_case,
    render_crate,
    rust_ident,
    sanitize_field_name,
    sanitize_register_name,
    write_workspace,
)
from spec2driver.models import RegisterMapIR
from spec2driver.verifier import averify_chip, verify_chip

REPO_ROOT = Path(__file__).resolve().parents[1]
HAS_CARGO = shutil.which("cargo") is not None
needs_cargo = pytest.mark.skipif(not HAS_CARGO, reason="cargo not installed")


def _gt(chip: str) -> RegisterMapIR:
    data = json.loads((REPO_ROOT / "ground_truth" / f"{chip}.json").read_text(encoding="utf-8"))
    return RegisterMapIR.model_validate(data)


def _reg(name: str, addr: str, width: int, access: str, reset: str | None = None,
         fields: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"name": name, "address": addr, "width_bits": width, "access": access, "reset_value": reset,
            "source_page": 3, "description": f"{name} register", "fields": fields or []}


def _fld(name: str, msb: int, lsb: int, access: str = "RW") -> dict[str, Any]:
    return {"name": name, "msb": msb, "lsb": lsb, "access": access, "description": name}


SYNTHETIC: dict[str, dict[str, Any]] = {
    # SPI, 16-bit register addresses, keyword field names, mixed 8/16/32-bit registers, chip id + init.
    "spi16": {
        "chip_id": "spi16", "part_number": "SPI16", "vendor": "Synthetic",
        "bus": {"protocol": "spi", "i2c_addresses": [], "spi_read_mask": "0x80", "address_bits": 16,
                "register_width_bits": 16, "byte_order": "big"},
        "chip_id_check": {"register_address": "0x0102", "expected_value": "0xBEEF", "source_page": 2},
        "registers": [
            _reg("WHO_AM_I", "0x0102", 16, "RO", "0xBEEF", [_fld("id", 15, 0, "RO")]),
            _reg("TYPE", "0x0200", 16, "RW", "0x0000",
                 [_fld("type", 15, 12), _fld("match", 3, 0), _fld("self", 4, 4)]),
            _reg("CMD", "0x0300", 8, "WO", None, [_fld("op", 7, 0, "WO")]),
            _reg("CFG32", "0x0400", 32, "RW", "0x00000001"),
            _reg("MODE_3D", "0x0500", 8, "RW", None),
        ],
        "init_sequence": [
            {"op": "read_expect", "register_address": "0x0102", "value": "0xBEEF", "source_page": 2},
            {"op": "write", "register_address": "0x0300", "value": "0x5A", "source_page": 2},
            {"op": "write", "register_address": "0x0400", "value": "0x12345678", "source_page": 2},
            {"op": "read_expect", "register_address": "0x0200", "value": "0x0000", "source_page": 2},
        ],
    },
    # I2C, little-endian 16/32-bit registers.
    "le_mixed": {
        "chip_id": "le_mixed", "part_number": "LE1", "vendor": "Synthetic",
        "bus": {"protocol": "i2c", "i2c_addresses": ["0x48"], "spi_read_mask": None, "address_bits": 8,
                "register_width_bits": 16, "byte_order": "little"},
        "chip_id_check": {"register_address": "0x00", "expected_value": "0x1234", "source_page": 1},
        "registers": [
            _reg("DEV_ID", "0x00", 16, "RO", "0x1234"),
            _reg("CTRL", "0x01", 16, "RW", "0x0000", [_fld("en", 0, 0), _fld("rate", 11, 8), _fld("st", 15, 15, "RO")]),
            _reg("COUNTER", "0x02", 32, "RW", "0x00000000", [_fld("lo", 15, 0), _fld("hi", 31, 16)]),
            _reg("RAW32", "0x03", 32, "RW", None),
            _reg("STAT", "0x04", 8, "RO", None, [_fld("busy", 7, 7, "RO")]),
        ],
        "init_sequence": [{"op": "write", "register_address": "0x01", "value": "0x0301", "source_page": 1}],
    },
    # I2C with 16-bit addresses, read-only registers only, no chip id, no init: minimal test surface.
    "ro_only": {
        "chip_id": "ro_only", "part_number": "RO1", "vendor": "Synthetic",
        "bus": {"protocol": "i2c", "i2c_addresses": ["0x20"], "spi_read_mask": None, "address_bits": 16,
                "register_width_bits": 8, "byte_order": "big"},
        "chip_id_check": None,
        "registers": [_reg("TEMP", "0x1000", 16, "RO"), _reg("FLAGS", "0x1002", 8, "RO", "0x00", [_fld("a", 0, 0, "RO")])],
        "init_sequence": [],
    },
    # SPI with a single write-only register and default read mask.
    "spi8_wo": {
        "chip_id": "spi8_wo", "part_number": "SPI8", "vendor": "Synthetic",
        "bus": {"protocol": "spi", "i2c_addresses": [], "spi_read_mask": None, "address_bits": 8,
                "register_width_bits": 8, "byte_order": "big"},
        "chip_id_check": None,
        "registers": [_reg("CMD", "0xF0", 8, "WO")],
        "init_sequence": [],
    },
}


def _synthetic(name: str) -> RegisterMapIR:
    return RegisterMapIR.model_validate(copy.deepcopy(SYNTHETIC[name]))


ALL_IRS = ["bme280", "ina219", *SYNTHETIC]


def _ir(name: str) -> RegisterMapIR:
    return _gt(name) if name in ("bme280", "ina219") else _synthetic(name)


# --------------------------------------------------------------------------- sanitizers


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("type", "type_"), ("match", "match_"), ("self", "self_"), ("in", "in_"), ("u8", "u8_"),
     ("3d_mode", "r_3d_mode"), ("osrs-t", "osrs_t"), ("a__b", "a_b"), ("__x__", "x"), ("mode", "mode"),
     ("", "r_")],
)
def test_rust_ident(raw: str, expected: str) -> None:
    assert rust_ident(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("ctrl_meas", "CTRL_MEAS"), ("Ctrl Meas", "CTRL_MEAS"), ("0xF4-ctrl", "REG_0XF4_CTRL"),
     ("temp__msb", "TEMP_MSB"), ("press.msb[7:0]", "PRESS_MSB_7_0"), ("1st", "REG_1ST")],
)
def test_sanitize_register_name(raw: str, expected: str) -> None:
    out = sanitize_register_name(raw)
    assert out == expected
    assert re.fullmatch(r"[A-Z][A-Z0-9_]*", out)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("OSRS_T", "osrs_t"), ("Type", "type_"), ("MATCH", "match_"), ("ref", "ref_"), ("7bit", "r_7bit"),
     ("im update", "im_update"), ("spi3w_en[0]", "spi3w_en_0")],
)
def test_sanitize_field_name(raw: str, expected: str) -> None:
    assert sanitize_field_name(raw) == expected


def test_pascal_case() -> None:
    assert pascal_case("CTRL_MEAS") == "CtrlMeas"
    assert pascal_case("DIG_T1_LSB") == "DigT1Lsb"
    assert pascal_case("SELF") == "SelfReg"


# --------------------------------------------------------------------------- rendering (no cargo)


@pytest.mark.parametrize("name", ALL_IRS)
def test_generation_is_byte_deterministic(tmp_path: Path, name: str) -> None:
    ir = _ir(name)
    a, b = tmp_path / "a" / name, tmp_path / "elsewhere" / "b" / name
    generate_crate(ir, a)
    generate_crate(RegisterMapIR.model_validate(json.loads(ir.model_dump_json())), b)
    files_a = sorted(p.relative_to(a).as_posix() for p in a.rglob("*") if p.is_file())
    files_b = sorted(p.relative_to(b).as_posix() for p in b.rglob("*") if p.is_file())
    assert files_a == files_b == ["Cargo.toml", "ir.json", "src/lib.rs", "src/regs.rs", "tests/bus_sim.rs"]
    for rel in files_a:
        assert (a / rel).read_bytes() == (b / rel).read_bytes(), rel
        assert str(tmp_path) not in (a / rel).read_text(encoding="utf-8")
    # Re-generation into the same directory leaves files untouched (no needless cargo rebuilds).
    mtimes = {rel: (a / rel).stat().st_mtime_ns for rel in files_a}
    generate_crate(ir, a)
    assert mtimes == {rel: (a / rel).stat().st_mtime_ns for rel in files_a}
    assert not list(a.rglob("*.tmp"))


@pytest.mark.parametrize("name", ALL_IRS)
def test_no_std_sources(name: str) -> None:
    files = render_crate(_ir(name))
    for rel in ("src/lib.rs", "src/regs.rs"):
        assert "std::" not in files[rel]
        assert "vec!" not in files[rel]
    assert "#![cfg_attr(not(test), no_std)]" in files["src/lib.rs"]
    sim = files["tests/bus_sim.rs"]
    # Every mock that is created is checked with done().
    assert sim.count("Mock::new(") == sim.count(".done()")


def test_ir_json_round_trips(tmp_path: Path) -> None:
    ir = _gt("bme280")
    generate_crate(ir, tmp_path / "bme280")
    text = (tmp_path / "bme280" / "ir.json").read_text(encoding="utf-8")
    assert RegisterMapIR.model_validate_json(text) == ir
    assert text.endswith("\n") and text.startswith("{\n  ")


def test_crate_manifest() -> None:
    cargo = render_crate(_gt("bme280"))["Cargo.toml"]
    assert 'name = "spec2driver-bme280"' in cargo
    assert 'embedded-hal = "1.0"' in cargo
    assert 'embedded-hal-mock = { version = "0.11", features = ["eh1"] }' in cargo
    assert 'name = "spec2driver-le_mixed"' in render_crate(_synthetic("le_mixed"))["Cargo.toml"]


def test_access_modes_drive_generated_api() -> None:
    lib = render_crate(_gt("bme280"))["src/lib.rs"]
    # RO: read only.
    assert "pub fn read_id(" in lib and "pub fn write_id(" not in lib
    assert "pub fn read_press_msb(" in lib and "pub fn write_press_msb(" not in lib
    # WO: write only.
    assert "pub fn write_reset(" in lib and "pub fn read_reset(" not in lib
    # RW: both.
    assert "pub fn read_ctrl_meas(" in lib and "pub fn write_ctrl_meas(" in lib
    assert "pub fn verify_chip_id(" in lib and "pub const DEFAULT_I2C_ADDR: u8 = 0x76;" in lib

    regs = render_crate(_gt("bme280"))["src/regs.rs"]
    assert "#[repr(u8)]" in regs
    assert "pub struct CtrlMeasBits(pub u8);" in regs
    assert "pub const fn with_osrs_t(self, val: u8) -> Self" in regs
    # RO register bitfields expose getters but no setters.
    assert "pub const fn measuring(self) -> u8" in regs
    assert "pub const fn with_measuring(" not in regs
    # WO register bitfields expose setters but no getters.
    assert "pub const fn with_reset(" in regs
    assert "pub const fn reset(self)" not in regs


def test_ina219_wire_format_is_big_endian_16_bit() -> None:
    files = render_crate(_gt("ina219"))
    assert "pub const RESET: u16 = 0x399F;" in files["src/regs.rs"]
    assert "Transaction::write(0x40, vec![0x00, 0x39, 0x9F])" in files["tests/bus_sim.rs"]
    assert "pub fn verify_chip_id" not in files["src/lib.rs"]
    assert "test_chip_id_handshake" not in files["tests/bus_sim.rs"]


def test_spi16_and_little_endian_wire_bytes() -> None:
    spi = render_crate(_synthetic("spi16"))
    assert "#[repr(u16)]" in spi["src/regs.rs"]
    assert "pub const SPI_READ_MASK: u8 = 0x80;" in spi["src/lib.rs"]
    # 16-bit address 0x0102 read: MSB first with the read flag; 0x0300 write: flag cleared.
    assert "Transaction::write_vec(vec![0x81, 0x02])" in spi["tests/bus_sim.rs"]
    assert "Transaction::write_vec(vec![0x03, 0x00, 0x5A])" in spi["tests/bus_sim.rs"]
    assert "Transaction::write_vec(vec![0x04, 0x00, 0x12, 0x34, 0x56, 0x78])" in spi["tests/bus_sim.rs"]
    assert "transaction_start()" in spi["tests/bus_sim.rs"]
    # Keyword field names are escaped.
    assert "pub const fn type_(self) -> u16" in spi["src/regs.rs"]
    assert "pub const fn with_match_(self, val: u16)" in spi["src/regs.rs"]

    le = render_crate(_synthetic("le_mixed"))
    assert "Transaction::write(0x48, vec![0x01, 0x01, 0x03])" in le["tests/bus_sim.rs"]
    assert "from_le_bytes" in le["src/lib.rs"] and "from_be_bytes" not in le["src/lib.rs"]
    assert "pub struct CounterBits(pub u32);" in le["src/regs.rs"]


def test_minimal_variant_has_only_applicable_tests() -> None:
    sim = render_crate(_synthetic("ro_only"))["tests/bus_sim.rs"]
    assert "embedded_hal_mock" not in sim
    assert "test_static_address_uniqueness" in sim
    for name in ("test_chip_id_handshake", "test_init_sequence", "test_rw_register_roundtrip"):
        assert name not in sim


def test_name_collisions_are_disambiguated() -> None:
    data = copy.deepcopy(SYNTHETIC["le_mixed"])
    data["registers"].append(_reg("RAW", "0x05", 8, "RW", None, [_fld("raw", 3, 0), _fld("from_raw", 7, 4)]))
    data["registers"].append(_reg("GENERATED_TESTS", "0x06", 8, "RW"))
    ctx = codegen.build_context(RegisterMapIR.model_validate(data))
    raw_reg = next(r for r in ctx["registers"] if r["name"] == "RAW")
    assert [f["method"] for f in raw_reg["fields"]] == ["raw_", "from_raw_"]
    gen = next(r for r in ctx["registers"] if r["name"] == "GENERATED_TESTS")
    assert gen["snake"] != "generated_tests"


def test_write_workspace(tmp_path: Path) -> None:
    write_workspace(tmp_path, ["ina219", "bme280", "ina219"])
    text = (tmp_path / "Cargo.toml").read_text(encoding="utf-8")
    assert 'resolver = "2"' in text
    assert text.index('"bme280"') < text.index('"ina219"')
    assert text.count('"ina219"') == 1


# --------------------------------------------------------------------------- real cargo (Gate 1b + 2)


@pytest.fixture(scope="session")
def cargo_target() -> Path:
    path = REPO_ROOT / "work" / "cargo_target"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.cargo
@needs_cargo
@pytest.mark.parametrize("name", ALL_IRS)
def test_verify_chip_green(tmp_path: Path, cargo_target: Path, name: str) -> None:
    ir = _ir(name)
    report = verify_chip(ir.chip_id, ir, tmp_path / ir.chip_id, cargo_target_dir=cargo_target)
    assert report.failures == []
    assert report.gate1a_pass and report.gate1b_pass and report.gate2_pass
    assert report.all_passed


@pytest.mark.cargo
@needs_cargo
def test_averify_chip_with_semaphore(tmp_path: Path, cargo_target: Path) -> None:
    async def main() -> list[bool]:
        sem = asyncio.Semaphore(2)
        reports = await asyncio.gather(
            *(averify_chip(n, _ir(n), tmp_path / n, cargo_target_dir=cargo_target, semaphore=sem)
              for n in ("ina219", "spi8_wo"))
        )
        return [r.all_passed for r in reports]

    assert asyncio.run(main()) == [True, True]


def test_gate1a_failure_stops_before_codegen(tmp_path: Path) -> None:
    data = json.loads(_gt("bme280").model_dump_json())
    data["registers"].append(dict(data["registers"][-1]))  # duplicate HUM_LSB
    ir = RegisterMapIR.model_validate(data)
    report = verify_chip("bme280", ir, tmp_path / "bme280", cargo_target_dir=tmp_path / "target")
    assert not report.gate1a_pass and not report.gate1b_pass and not report.gate2_pass
    assert {f.gate for f in report.failures} == {"gate1a"}
    assert not (tmp_path / "bme280").exists()


def _sabotaged_generate(edits: dict[str, tuple[str, str]]):
    real = codegen.generate_crate

    def generate(ir: RegisterMapIR, crate_dir: Path) -> None:
        real(ir, crate_dir)
        for rel, (old, new) in edits.items():
            path = Path(crate_dir) / rel
            text = path.read_text(encoding="utf-8")
            assert old in text, (rel, old)
            path.write_text(text.replace(old, new, 1), encoding="utf-8")

    return generate


@pytest.mark.cargo
@needs_cargo
def test_verifier_flags_warnings_and_maps_to_register(tmp_path: Path, cargo_target: Path, monkeypatch) -> None:
    edits = {
        "src/lib.rs": (
            "pub fn read_ctrl_meas(&mut self) -> Result<u8, DriverError<E>> {\n",
            "pub fn read_ctrl_meas(&mut self) -> Result<u8, DriverError<E>> {\n        let unused_probe = 1u8;\n",
        )
    }
    monkeypatch.setattr(codegen, "generate_crate", _sabotaged_generate(edits))
    ir = _gt("bme280")
    report = verify_chip("bme280", ir, tmp_path / "bme280", cargo_target_dir=cargo_target)
    assert report.gate1a_pass and not report.gate1b_pass
    warn = [f for f in report.failures if "unused_probe" in f.error_text]
    assert warn and warn[0].gate == "gate1b"
    assert warn[0].error_text.startswith("[rustc warning]")
    assert (warn[0].register_name, warn[0].source_page) == ("CTRL_MEAS", 29)
    # The same diagnostic replayed by later cargo invocations is reported once.
    assert len(warn) == 1


@pytest.mark.cargo
@needs_cargo
def test_verifier_maps_bus_sim_failures(tmp_path: Path, cargo_target: Path, monkeypatch) -> None:
    # Corrupt the expected wire bytes of the init sequence's ctrl_meas write (step 2, p.29), and make a
    # regs.rs bitfield unit test for CONFIG fail at runtime.
    edits = {
        "tests/bus_sim.rs": ("Transaction::write(0x76, vec![0xF4, 0x27])", "Transaction::write(0x76, vec![0xF4, 0x28])"),
        "src/regs.rs": ("assert_eq!(set.raw(), ConfigBits::T_SB_MASK);", "assert_eq!(set.raw(), 0x01);"),
    }
    monkeypatch.setattr(codegen, "generate_crate", _sabotaged_generate(edits))
    ir = _gt("bme280")
    report = verify_chip("bme280", ir, tmp_path / "bme280", cargo_target_dir=cargo_target)
    assert report.gate1a_pass and not report.gate1b_pass and not report.gate2_pass
    unit = [f for f in report.failures if f.gate == "gate1b"]
    assert any("config_bitfields" in f.error_text and f.register_name == "CONFIG" and f.source_page == 30
               for f in unit), unit
    sim = [f for f in report.failures if f.gate == "gate2"]
    assert len(sim) == 1 and "test_init_sequence" in sim[0].error_text
    assert (sim[0].register_name, sim[0].source_page) == ("CTRL_MEAS", 29)


def test_nonzero_exit_without_diagnostics_is_a_failure(tmp_path: Path) -> None:
    loc = verifier._Locator(_gt("ina219"), tmp_path)
    res = verifier.CargoResult(["test", "--lib"], 101, "", "error: failed to parse manifest at `Cargo.toml`\n")
    failures, had_errors = verifier._analyze(res, "gate1b", loc, set(), tests=True)
    assert len(failures) == 1 and "failed to parse manifest" in failures[0].error_text
    timeout = verifier.CargoResult(["test"], -1, "", "", timed_out=True)
    failures, had_errors = verifier._analyze(timeout, "gate2", loc, set(), tests=True)
    assert had_errors and failures[0].error_text.startswith("[timeout]")
