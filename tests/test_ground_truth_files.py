"""Self-consistency checks for every hand-verified ground-truth register map in `ground_truth/*.json`.

These run offline at $0 and guard the Gate 3 F1 benchmark against malformed references.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from spec2driver.models import RegisterMapIR, load_schema

REPO_ROOT = Path(__file__).resolve().parents[1]
GT_DIR = REPO_ROOT / "ground_truth"
GT_FILES = sorted(GT_DIR.glob("*.json"))
UPPER_HEX = re.compile(r"^0x[0-9A-F]+$")
RUST_KEYWORDS = frozenset(
    [
        "as",
        "async",
        "await",
        "break",
        "const",
        "continue",
        "crate",
        "dyn",
        "else",
        "enum",
        "extern",
        "false",
        "fn",
        "for",
        "if",
        "impl",
        "in",
        "let",
        "loop",
        "match",
        "mod",
        "move",
        "mut",
        "pub",
        "ref",
        "return",
        "self",
        "static",
        "struct",
        "super",
        "trait",
        "true",
        "type",
        "unsafe",
        "use",
        "where",
        "while",
        "abstract",
        "become",
        "box",
        "do",
        "final",
        "macro",
        "override",
        "priv",
        "try",
        "typeof",
        "unsized",
        "virtual",
        "yield",
    ]
)


def _load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def test_ground_truth_files_present() -> None:
    assert GT_FILES, "no ground_truth/*.json files found"


@pytest.fixture(params=GT_FILES, ids=[p.stem for p in GT_FILES])
def gt(request: pytest.FixtureRequest) -> tuple[Path, dict[str, Any]]:
    path: Path = request.param
    return path, _load(path)


def test_schema_and_pydantic_valid(gt: tuple[Path, dict[str, Any]]) -> None:
    path, data = gt
    errors = sorted(Draft202012Validator(load_schema("RegisterMapIR")).iter_errors(data), key=str)
    assert not errors, [e.message for e in errors]
    ir = RegisterMapIR.model_validate(data)
    assert ir.chip_id == path.stem


def test_hex_strings_are_uppercase(gt: tuple[Path, dict[str, Any]]) -> None:
    _, data = gt
    values: list[str] = list(data["bus"]["i2c_addresses"])
    if data["bus"]["spi_read_mask"] is not None:
        values.append(data["bus"]["spi_read_mask"])
    if data["chip_id_check"] is not None:
        values += [data["chip_id_check"]["register_address"], data["chip_id_check"]["expected_value"]]
    for reg in data["registers"]:
        values.append(reg["address"])
        if reg["reset_value"] is not None:
            values.append(reg["reset_value"])
    for step in data["init_sequence"]:
        values += [step["register_address"], step["value"]]
    bad = [v for v in values if not UPPER_HEX.match(v)]
    assert not bad, f"non-uppercase hex values: {bad}"


def test_unique_register_addresses_and_names(gt: tuple[Path, dict[str, Any]]) -> None:
    ir = RegisterMapIR.model_validate(gt[1])
    addrs = [r.address_int for r in ir.registers]
    names = [r.name for r in ir.registers]
    assert len(addrs) == len(set(addrs)), "duplicate register addresses"
    assert len(names) == len(set(names)), "duplicate register names"


def test_fields_within_width_and_non_overlapping(gt: tuple[Path, dict[str, Any]]) -> None:
    ir = RegisterMapIR.model_validate(gt[1])
    for reg in ir.registers:
        used: set[int] = set()
        names: set[str] = set()
        for f in reg.fields:
            assert f.lsb <= f.msb < reg.width_bits, f"{reg.name}.{f.name}: bad span [{f.msb}, {f.lsb}]"
            span = set(range(f.lsb, f.msb + 1))
            assert not (used & span), f"{reg.name}.{f.name} overlaps another field"
            used |= span
            assert f.name not in names, f"{reg.name}: duplicate field name {f.name}"
            assert f.name not in RUST_KEYWORDS, f"{reg.name}: field name {f.name} is a Rust keyword"
            names.add(f.name)
            if reg.access == "RO":
                assert f.access == "RO", f"{reg.name}.{f.name}: writable field in a read-only register"


def test_reset_values_fit_width(gt: tuple[Path, dict[str, Any]]) -> None:
    ir = RegisterMapIR.model_validate(gt[1])
    for reg in ir.registers:
        if reg.reset_value is not None:
            assert int(reg.reset_value, 16) < (1 << reg.width_bits), f"{reg.name}: reset value exceeds width"


def test_addresses_fit_bus_address_space(gt: tuple[Path, dict[str, Any]]) -> None:
    ir = RegisterMapIR.model_validate(gt[1])
    max_addr = (1 << ir.bus.address_bits) - 1
    for reg in ir.registers:
        assert reg.address_int <= max_addr, f"{reg.name}: address exceeds {ir.bus.address_bits}-bit space"


def test_init_sequence_targets_valid(gt: tuple[Path, dict[str, Any]]) -> None:
    ir = RegisterMapIR.model_validate(gt[1])
    assert 1 <= len(ir.init_sequence) <= 4
    for step in ir.init_sequence:
        reg = ir.register_by_address(step.register_address)
        assert reg is not None, f"init step targets unknown register {step.register_address}"
        if step.op == "write":
            assert reg.access != "RO", f"init step writes read-only register {reg.name}"
        assert int(step.value, 16) < (1 << reg.width_bits), f"init value too wide for {reg.name}"


def test_chip_id_check_consistent(gt: tuple[Path, dict[str, Any]]) -> None:
    ir = RegisterMapIR.model_validate(gt[1])
    if ir.chip_id_check is None:
        pytest.skip("datasheet documents no fixed ID register")
    reg = ir.register_by_address(ir.chip_id_check.register_address)
    assert reg is not None, "chip_id_check register missing from registers[]"
    assert reg.access == "RO"
    if reg.reset_value is not None:
        assert int(reg.reset_value, 16) == int(ir.chip_id_check.expected_value, 16)


def test_bus_metadata(gt: tuple[Path, dict[str, Any]]) -> None:
    ir = RegisterMapIR.model_validate(gt[1])
    if ir.bus.protocol == "i2c":
        assert ir.bus.i2c_addresses, "i2c chip without addresses"
        assert ir.bus.spi_read_mask is None
        for a in ir.bus.i2c_addresses:
            assert 0x08 <= int(a, 16) <= 0x77, f"i2c address {a} outside 0x08-0x77"
    else:
        assert ir.bus.spi_read_mask is not None, "spi chip without read mask"


def test_source_pages_within_datasheet(gt: tuple[Path, dict[str, Any]]) -> None:
    path, data = gt
    manifest_path = REPO_ROOT / "datasheets" / "manifest.json"
    if not manifest_path.is_file():
        pytest.skip("datasheets/manifest.json not generated")
    chips = {c["chip_id"]: c for c in _load(manifest_path)["chips"]}
    entry = chips.get(path.stem)
    if entry is None or not entry.get("page_count"):
        pytest.skip("chip has no fetched datasheet in the manifest")
    pages = [r["source_page"] for r in data["registers"]] + [s["source_page"] for s in data["init_sequence"]]
    if data["chip_id_check"] is not None:
        pages.append(data["chip_id_check"]["source_page"])
    assert max(pages) <= entry["page_count"], "source_page beyond the datasheet page count"
