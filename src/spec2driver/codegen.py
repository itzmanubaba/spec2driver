"""Stage 3 — deterministic Jinja2 `#![no_std]` Rust crate generation (spec 04). Zero LLM calls.

Every name that reaches Rust source is sanitized here (spec 04 §6, spec 03 §3); all numeric
literals and expected wire bytes are pre-computed in Python so the templates are pure layout and the
Gate 2 bus simulation checks the Rust driver against an independent Python model of the wire format.
Output is byte-deterministic for a given IR: no timestamps, no absolute paths, no dict-order leaks.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from spec2driver.config import REPO_ROOT
from spec2driver.models import BitField, RegisterMapIR

TEMPLATES_DIR = REPO_ROOT / "templates"

# Strict + reserved keywords (2015-2024 editions) plus primitive type names, which a module or
# function could otherwise shadow.
RUST_KEYWORDS = frozenset(
    """
    as async await break const continue crate dyn else enum extern false fn for gen if impl in let loop
    match mod move mut pub ref return self static struct super trait true try type unsafe use where while
    abstract become box do final macro override priv typeof unsized virtual yield union
    u8 u16 u32 u64 u128 usize i8 i16 i32 i64 i128 isize f32 f64 bool char str
    """.split()  # noqa: SIM905
)

RAW_TYPES = {8: "u8", 16: "u16", 32: "u32"}
HEX_DIGITS = {8: 2, 16: 4, 32: 8}
# Pattern used to derive distinctive per-byte test values (so byte-order bugs are visible on the wire).
_TEST_PATTERN = 0xA5C3_96E1
# Names generated in the register Bits impl / regs module that register- or field-derived names must avoid.
_RESERVED_FIELD_METHODS = frozenset({"raw", "from_raw"})
_RESERVED_REG_MODULES = frozenset({"generated_tests"})


# --------------------------------------------------------------------------- sanitizers


def _collapse(text: str) -> str:
    text = re.sub(r"[^0-9A-Za-z]", "_", text)
    text = re.sub(r"_+", "_", text)
    return text.strip("_")


def rust_ident(name: str) -> str:
    """Make `name` a valid snake-ish Rust identifier: strip non-alnum, collapse `_`, prefix `r_` when it
    starts with a digit, append `_` to Rust keywords (`type` -> `type_`)."""
    ident = _collapse(name)
    if not ident:
        ident = "r_"
    elif ident[0].isdigit():
        ident = "r_" + ident
    if ident in RUST_KEYWORDS or ident.lower() == "self":
        ident += "_"
    return ident


def sanitize_register_name(name: str) -> str:
    """UPPER_SNAKE_CASE register name; prefix `REG_` when it would start with a digit (spec 03 §3)."""
    ident = _collapse(name).upper()
    if not ident:
        return "REG"
    if ident[0].isdigit():
        ident = "REG_" + ident
    return ident


def sanitize_field_name(name: str) -> str:
    """lower_snake_case field name, keyword-escaped (`type` -> `type_`), `r_` prefix for leading digit."""
    return rust_ident(_collapse(name).lower())


def pascal_case(upper_snake: str) -> str:
    parts = [p for p in _collapse(upper_snake).split("_") if p]
    out = "".join(p[0].upper() + p[1:].lower() for p in parts) or "Reg"
    if out[0].isdigit():
        out = "R" + out
    if out == "Self":
        out = "SelfReg"
    return out


def _unique(base: str, taken: set[str], sep: str = "_") -> str:
    """Return `base` or the first `base<sep>N` not in `taken`; records the result in `taken`."""
    if base not in taken:
        taken.add(base)
        return base
    stem = base.rstrip("_")
    n = 2
    while f"{stem}{sep}{n}" in taken:
        n += 1
    out = f"{stem}{sep}{n}"
    taken.add(out)
    return out


# --------------------------------------------------------------------------- context building


def _hex(value: int, bits: int) -> str:
    return f"0x{value:0{HEX_DIGITS[bits]}X}"


def _byte_list(value: int, nbytes: int, order: str) -> str:
    data = value.to_bytes(nbytes, "big" if order == "big" else "little")
    return ", ".join(f"0x{b:02X}" for b in data)


def _addr_bytes(address: int, address_bits: int) -> list[int]:
    return list(address.to_bytes(address_bits // 8, "big"))


def _fmt_bytes(data: Iterable[int]) -> str:
    return ", ".join(f"0x{b:02X}" for b in data)


def _comment(text: str) -> str:
    """Single-line, comment-safe text."""
    return re.sub(r"\s+", " ", text).strip().replace("*/", "* /")


def _field_ctx(fields: list[BitField], reg_access: str, raw: str, width: int) -> list[dict[str, Any]]:
    taken: set[str] = set(_RESERVED_FIELD_METHODS)
    mask_names: set[str] = set()
    out: list[dict[str, Any]] = []
    for f in fields:
        base = sanitize_field_name(f.name)
        while base in taken or f"with_{base}" in taken:
            base += "_"
        taken.add(base)
        taken.add(f"with_{base}")
        mask_const = _unique(base.rstrip("_").upper() + "_MASK", mask_names)
        w = f.msb - f.lsb + 1
        m = (1 << w) - 1
        shifted = (m << f.lsb) & ((1 << width) - 1)
        getter = f.access in ("RO", "RW") or reg_access in ("RO", "RW")
        setter = f.access in ("WO", "RW") and reg_access in ("WO", "RW")
        out.append(
            {
                "name": f.name,
                "method": base,
                "mask_const": mask_const,
                "msb": f.msb,
                "lsb": f.lsb,
                "width": w,
                "mask": _hex(m & ((1 << width) - 1), width),
                "mask_int": m,
                "shifted_mask": _hex(shifted, width),
                "shifted_mask_int": shifted,
                "getter": getter,
                "setter": setter,
                "access": f.access,
                "description": _comment(f.description),
                "raw": raw,
            }
        )
    return out


def _register_ctx(ir: RegisterMapIR) -> list[dict[str, Any]]:
    bus = ir.bus
    order = bus.byte_order
    snakes: set[str] = set(_RESERVED_REG_MODULES)
    pascals: set[str] = set()
    regs: list[dict[str, Any]] = []
    for reg in ir.registers:
        upper = sanitize_register_name(reg.name)
        snake = _unique(rust_ident(upper.lower()), snakes)
        pascal = _unique(pascal_case(upper), pascals, sep="R")
        raw = RAW_TYPES[reg.width_bits]
        addr = reg.address_int
        reset = int(reg.reset_value, 16) if reg.reset_value is not None else None
        regs.append(
            {
                "name": reg.name,
                "snake": snake,
                "test_fn": snake.rstrip("_") + "_bitfields",
                "pascal": pascal,
                "bits_struct": f"{pascal}Bits",
                "address_int": addr,
                "address": _hex(addr, bus.address_bits),
                "addr_type": RAW_TYPES[bus.address_bits],
                "width_bits": reg.width_bits,
                "nbytes": reg.width_bits // 8,
                "raw": raw,
                "access": reg.access,
                "readable": reg.access in ("RO", "RW"),
                "writable": reg.access in ("WO", "RW"),
                "reset": _hex(reset & ((1 << reg.width_bits) - 1), reg.width_bits) if reset is not None else None,
                "source_page": reg.source_page,
                "description": _comment(reg.description),
                "fields": _field_ctx(reg.fields, reg.access, raw, reg.width_bits),
                "from_bytes": f"from_{order[0]}e_bytes",
                "to_bytes": f"to_{order[0]}e_bytes",
            }
        )
    return regs


def _i2c_addr_literal(ir: RegisterMapIR) -> str:
    return f"0x{int(ir.bus.i2c_addresses[0], 16):02X}" if ir.bus.i2c_addresses else "0x00"


def _wire_read(ir: RegisterMapIR, address: int, value: int, nbytes: int) -> list[str]:
    """Expected mock transactions (Rust expressions, one per line) for reading `value` from `address`."""
    bus = ir.bus
    addr = _addr_bytes(address, bus.address_bits)
    data = _byte_list(value, nbytes, bus.byte_order)
    if bus.protocol == "i2c":
        return [f"Transaction::write_read({_i2c_addr_literal(ir)}, vec![{_fmt_bytes(addr)}], vec![{data}]),"]
    addr[0] |= _spi_mask(ir)
    return [
        "Transaction::transaction_start(),",
        f"Transaction::write_vec(vec![{_fmt_bytes(addr)}]),",
        f"Transaction::read_vec(vec![{data}]),",
        "Transaction::transaction_end(),",
    ]


def _wire_write(ir: RegisterMapIR, address: int, value: int, nbytes: int) -> list[str]:
    """Expected mock transactions (Rust expressions, one per line) for writing `value` to `address`."""
    bus = ir.bus
    addr = _addr_bytes(address, bus.address_bits)
    data = _byte_list(value, nbytes, bus.byte_order)
    if bus.protocol == "i2c":
        return [f"Transaction::write({_i2c_addr_literal(ir)}, vec![{_fmt_bytes(addr)}, {data}]),"]
    addr[0] &= ~_spi_mask(ir) & 0xFF
    return [
        "Transaction::transaction_start(),",
        f"Transaction::write_vec(vec![{_fmt_bytes(addr)}, {data}]),",
        "Transaction::transaction_end(),",
    ]


def _spi_mask(ir: RegisterMapIR) -> int:
    return int(ir.bus.spi_read_mask, 16) if ir.bus.spi_read_mask else 0x80


def _pick_roundtrip(regs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rw = [r for r in regs if r["access"] == "RW"]
    with_fields = [r for r in rw if any(f["getter"] and f["setter"] for f in r["fields"])]
    without = [r for r in rw if r not in with_fields]
    return (with_fields + without)[:3]


def build_context(ir: RegisterMapIR) -> dict[str, Any]:
    """Pure function IR -> template context (exposed for tests)."""
    bus = ir.bus
    regs = _register_ctx(ir)
    by_addr = {r["address_int"]: r for r in regs}
    addr_type = RAW_TYPES[bus.address_bits]
    lib_name = f"spec2driver_{ir.chip_id}"

    chip_id: dict[str, Any] | None = None
    if ir.chip_id_check is not None:
        cid_addr = int(ir.chip_id_check.register_address, 16)
        reg = by_addr.get(cid_addr)
        width = reg["width_bits"] if reg else bus.register_width_bits
        expected = int(ir.chip_id_check.expected_value, 16) & ((1 << width) - 1)
        mismatch = expected ^ 0x1
        chip_id = {
            "address": _hex(cid_addr, bus.address_bits),
            "expected": _hex(expected, 32),
            "expected_raw": _hex(expected, width),
            "mismatch": _hex(mismatch, 32),
            "nbytes": width // 8,
            "raw": RAW_TYPES[width],
            "register": reg["name"] if reg else None,
            "source_page": ir.chip_id_check.source_page,
            "from_bytes": f"from_{bus.byte_order[0]}e_bytes",
            "ok_wire": _wire_read(ir, cid_addr, expected, width // 8),
            "bad_wire": _wire_read(ir, cid_addr, mismatch, width // 8),
        }

    init_steps: list[dict[str, Any]] = []
    for i, step in enumerate(ir.init_sequence):
        a = int(step.register_address, 16)
        reg = by_addr.get(a)
        width = reg["width_bits"] if reg else bus.register_width_bits
        value = int(step.value, 16) & ((1 << width) - 1)
        is_chip_id = (
            ir.chip_id_check is not None and int(ir.chip_id_check.register_address, 16) == a
        )
        init_steps.append(
            {
                "index": i,
                "op": step.op,
                "address": _hex(a, bus.address_bits),
                "register": reg["name"] if reg else None,
                "value": _hex(value, width),
                "value32": _hex(value, 32),
                "nbytes": width // 8,
                "raw": RAW_TYPES[width],
                "source_page": step.source_page,
                "is_chip_id": is_chip_id,
                "wire": _wire_read(ir, a, value, width // 8)
                if step.op == "read_expect"
                else _wire_write(ir, a, value, width // 8),
            }
        )

    roundtrips: list[dict[str, Any]] = []
    for reg in _pick_roundtrip(regs):
        width = reg["width_bits"]
        field = next((f for f in reg["fields"] if f["getter"] and f["setter"]), None)
        if field is not None:
            fval = (_TEST_PATTERN >> field["lsb"]) & field["mask_int"] or field["mask_int"]
            value = (fval << field["lsb"]) & ((1 << width) - 1)
            fctx = {**field, "value": _hex(fval, width)}
        else:
            value = _TEST_PATTERN & ((1 << width) - 1)
            fctx = None
        roundtrips.append(
            {
                "reg": reg,
                "field": fctx,
                "value": _hex(value, width),
                "write_wire": _wire_write(ir, reg["address_int"], value, width // 8),
                "read_wire": _wire_read(ir, reg["address_int"], value, width // 8),
            }
        )

    needs_read = any(r["readable"] for r in regs) or chip_id is not None or any(
        s["op"] == "read_expect" for s in init_steps
    )
    needs_write = any(r["writable"] for r in regs) or any(s["op"] == "write" for s in init_steps)
    return {
        "chip_id": ir.chip_id,
        "part_number": _comment(ir.part_number),
        "vendor": _comment(ir.vendor),
        "lib_name": lib_name,
        "protocol": bus.protocol,
        "address_bits": bus.address_bits,
        "addr_type": addr_type,
        "addr_nbytes": bus.address_bits // 8,
        "byte_order": bus.byte_order,
        "to_bytes_name": f"to_{bus.byte_order[0]}e_bytes",
        "from_bytes_name": f"from_{bus.byte_order[0]}e_bytes",
        "address_limit": f"0x{1 << bus.address_bits:X}",
        "default_i2c_addr": _i2c_addr_literal(ir),
        "spi_read_mask": f"0x{_spi_mask(ir):02X}",
        "repr": addr_type,
        "registers": regs,
        "chip_id_check": chip_id,
        "init_steps": init_steps,
        "roundtrips": roundtrips,
        "needs_read": needs_read,
        "needs_write": needs_write,
        "has_bus_tests": bool(chip_id or init_steps or roundtrips),
    }


# --------------------------------------------------------------------------- rendering & IO


def _env(templates_dir: Path | None = None) -> Environment:
    return Environment(
        loader=FileSystemLoader(str(templates_dir or TEMPLATES_DIR)),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        autoescape=False,
    )


def atomic_write_text(path: Path, text: str) -> bool:
    """Write `text` atomically (tmp + os.replace). Skips the write when bytes are unchanged so cargo
    does not see a fresh mtime. Returns True when the file was (re)written."""
    data = text.encode("utf-8")
    if path.is_file() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return True


def render_crate(ir: RegisterMapIR, templates_dir: Path | None = None) -> dict[str, str]:
    """Render every crate file to text, keyed by crate-relative POSIX path."""
    env = _env(templates_dir)
    ctx = build_context(ir)
    ir_json = json.dumps(ir.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    return {
        "Cargo.toml": env.get_template("crate_Cargo.toml.j2").render(**ctx),
        "src/lib.rs": env.get_template("lib.rs.j2").render(**ctx),
        "src/regs.rs": env.get_template("regs.rs.j2").render(**ctx),
        "tests/bus_sim.rs": env.get_template("bus_sim.rs.j2").render(**ctx),
        "ir.json": ir_json,
    }


def generate_crate(ir: RegisterMapIR, crate_dir: Path) -> None:
    """Render the crate for `ir` into `crate_dir` (atomic, deterministic writes)."""
    crate_dir = Path(crate_dir)
    for rel, text in render_crate(ir).items():
        atomic_write_text(crate_dir / rel, text)


def write_workspace(workspace_dir: Path, members: list[str]) -> None:
    """Write `<workspace_dir>/Cargo.toml` listing `members` (sorted, de-duplicated, resolver 2)."""
    env = _env()
    text = env.get_template("workspace_Cargo.toml.j2").render(members=sorted(set(members)))
    atomic_write_text(Path(workspace_dir) / "Cargo.toml", text)

