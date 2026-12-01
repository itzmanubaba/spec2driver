"""Stage 3 — deterministic, zero-token Rust crate generation (Spec 04).

`RegisterMapIR` -> `#![no_std]` embedded-hal 1.0 crate via Jinja2 templates in `templates/`.
All literals (masks, wire bytes, test vectors) are computed here so the templates stay logic-free.
"""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from spec2driver.checkpoint import atomic_write_text
from spec2driver.config import REPO_ROOT
from spec2driver.models import RegisterMapIR

TEMPLATES_DIR = REPO_ROOT / "templates"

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
        "final",
        "fn",
        "for",
        "if",
        "impl",
        "in",
        "let",
        "loop",
        "macro",
        "match",
        "mod",
        "move",
        "mut",
        "override",
        "priv",
        "pub",
        "ref",
        "return",
        "self",
        "Self",
        "static",
        "struct",
        "super",
        "trait",
        "true",
        "try",
        "type",
        "typeof",
        "unsafe",
        "unsized",
        "use",
        "virtual",
        "where",
        "while",
        "yield",
        "abstract",
        "become",
        "box",
        "do",
        "gen",
    ]
)
# Methods every bitfield struct already defines.
_RESERVED_FIELD_IDENTS = frozenset({"raw", "from_raw"})
RAW_TYPES = {8: "u8", 16: "u16", 32: "u32"}
MAX_RW_TESTS = 3


# --------------------------------------------------------------------------- identifiers


def rust_ident(name: str) -> str:
    """Sanitize to a valid Rust identifier: non-alnum -> `_`, collapse `_`, digit prefix, keyword escape."""
    s = re.sub(r"[^0-9A-Za-z_]", "_", name)
    s = re.sub(r"_+", "_", s).strip("_") or "x"
    if s[0].isdigit():
        s = ("R_" if s[0:1].isupper() or s.isupper() else "r_") + s
    if s in RUST_KEYWORDS:
        s += "_"
    return s


def sanitize_register_name(name: str) -> str:
    """Register name -> snake_case module/method identifier."""
    return rust_ident(name.lower())


def sanitize_field_name(name: str) -> str:
    """Field name -> snake_case method identifier that cannot clash with `raw`/`from_raw`."""
    ident = rust_ident(name.lower())
    if ident in _RESERVED_FIELD_IDENTS:
        ident += "_field"
    return ident


def _pascal(name: str) -> str:
    parts = [p for p in re.split(r"[^0-9A-Za-z]+", name) if p]
    out = "".join(p[:1].upper() + p[1:].lower() for p in parts) or "Reg"
    if out[0].isdigit():
        out = "R" + out
    return "Self_" if out == "Self" else out


def _doc(text: str, limit: int = 140) -> str:
    one = " ".join(text.split())
    return (one[: limit - 1] + "…") if len(one) > limit else one


def _hex(v: int, bits: int) -> str:
    digits = max(2, (bits + 3) // 4)
    return f"0x{v:0{digits}X}"


def _bytes(value: int, nbytes: int, order: str) -> list[str]:
    return [f"0x{b:02X}" for b in value.to_bytes(nbytes, "big" if order == "big" else "little")]


# --------------------------------------------------------------------------- context


def build_context(ir: RegisterMapIR) -> dict[str, Any]:
    """Compute every literal the templates need (pure function, unit-testable)."""
    bus = ir.bus
    addr_ty = RAW_TYPES[bus.address_bits]
    addr_nbytes = bus.address_bits // 8
    order = bus.byte_order
    bo = "be" if order == "big" else "le"
    read_mask = int(bus.spi_read_mask, 16) if bus.spi_read_mask else 0x80

    def addr_bytes(addr: int, *, read: bool) -> list[str]:
        raw = list(addr.to_bytes(addr_nbytes, "big"))
        if bus.protocol == "spi":
            raw[0] = (raw[0] | read_mask) if read else (raw[0] & ~read_mask & 0xFF)
        return [f"0x{b:02X}" for b in raw]

    regs_by_addr = {r.address_int: r for r in ir.registers}
    used_pascal: set[str] = set()
    registers: list[dict[str, Any]] = []
    rw_candidates: list[dict[str, Any]] = []

    for reg in ir.registers:
        width = reg.width_bits
        raw_ty = RAW_TYPES[width]
        pascal = _pascal(reg.name)
        if pascal in used_pascal:
            pascal = f"{pascal}At{reg.address_int:X}"
        used_pascal.add(pascal)
        module_plain = reg.name.lower()
        writable_reg = reg.access in ("WO", "RW")
        fields = []
        for f in reg.fields:
            w = f.msb - f.lsb + 1
            fmax = (1 << w) - 1
            fields.append(
                {
                    "name": f.name,
                    "ident": sanitize_field_name(f.name),
                    "const": f.name.upper(),
                    "msb": f.msb,
                    "lsb": f.lsb,
                    "access": f.access,
                    "doc": _doc(f.description),
                    "mask_lit": _hex(fmax << f.lsb, width),
                    "max_lit": _hex(fmax, width),
                    "max": fmax,
                    "getter": f.access in ("RO", "RW"),
                    "setter": f.access in ("WO", "RW") and writable_reg,
                }
            )
        r: dict[str, Any] = {
            "name": reg.name,
            "pascal": pascal,
            "struct": f"{pascal}Bits",
            "module": sanitize_register_name(reg.name),
            "module_plain": module_plain,
            "addr": reg.address_int,
            "addr_lit": _hex(reg.address_int, bus.address_bits),
            "raw_ty": raw_ty,
            "width": width,
            "width_max_lit": _hex((1 << width) - 1, width),
            "all_ones_lit": _hex((1 << width) - 1, width),
            "nbytes": width // 8,
            "reset_lit": _hex(int(reg.reset_value, 16), width) if reg.reset_value is not None else None,
            "access": reg.access,
            "readable": reg.access in ("RO", "RW"),
            "writable": writable_reg,
            "source_page": reg.source_page,
            "doc": _doc(reg.description) or reg.name,
            "fields": fields,
        }
        registers.append(r)
        if reg.access == "RW":
            rw_candidates.append(r)

    # Gate 2 RW round-trip vectors: prefer registers with a settable bitfield.
    rw_candidates.sort(key=lambda r: (not any(f["setter"] and f["getter"] for f in r["fields"]),))
    rw_tests = []
    for r in rw_candidates[:MAX_RW_TESTS]:
        settable = [f for f in r["fields"] if f["setter"] and f["getter"]]
        if settable:
            f = settable[0]
            value = f["max"] << f["lsb"]
            field, field_max = f["ident"], f["max_lit"]
        else:
            value = int.from_bytes(bytes([0xA5, 0x5A, 0xC3, 0x3C][: r["nbytes"]]), "big")
            field, field_max = None, None
        rw_tests.append(
            {
                "module_plain": r["module_plain"],
                "struct": r["struct"],
                "raw_ty": r["raw_ty"],
                "field": field,
                "field_max": field_max,
                "value_lit": _hex(value, r["width"]),
                "bytes": _bytes(value, r["nbytes"], order),
                "wr_addr": addr_bytes(r["addr"], read=False),
                "rd_addr": addr_bytes(r["addr"], read=True),
            }
        )

    def width_of(addr: int) -> int:
        target = regs_by_addr.get(addr)
        return target.width_bits if target else bus.register_width_bits

    chip_id = None
    if ir.chip_id_check is not None:
        cic = ir.chip_id_check
        a = int(cic.register_address, 16)
        w = width_of(a)
        v = int(cic.expected_value, 16)
        chip_id = {
            "addr_lit": _hex(a, bus.address_bits),
            "ty": RAW_TYPES[w],
            "nbytes": w // 8,
            "value_lit": _hex(v, w),
            "source_page": cic.source_page,
            "bytes": _bytes(v, w // 8, order),
            "bad_bytes": _bytes(v ^ 0x1, w // 8, order),
            "rd_addr": addr_bytes(a, read=True),
        }

    init_steps = []
    for s in ir.init_sequence:
        a = int(s.register_address, 16)
        w = width_of(a)
        v = int(s.value, 16)
        init_steps.append(
            {
                "op": s.op,
                "addr_lit": _hex(a, bus.address_bits),
                "ty": RAW_TYPES[w],
                "nbytes": w // 8,
                "value_lit": _hex(v, w),
                "source_page": s.source_page,
                "bytes": _bytes(v, w // 8, order),
                "wr_addr": addr_bytes(a, read=False),
                "rd_addr": addr_bytes(a, read=True),
            }
        )

    return {
        "chip_id_str": ir.chip_id,
        "chip_id": chip_id,
        "lib_name": f"spec2driver_{ir.chip_id}",
        "part_number": _doc(ir.part_number, 60),
        "vendor": _doc(ir.vendor, 60).replace('"', "'"),
        "protocol": bus.protocol,
        "addr_ty": addr_ty,
        "bo": bo,
        "i2c_addr_lit": _hex(int(bus.i2c_addresses[0], 16), 8) if bus.i2c_addresses else "0x00",
        "spi_read_mask_lit": _hex(read_mask, 8),
        "registers": registers,
        "rw_tests": rw_tests,
        "init_steps": init_steps,
    }


# --------------------------------------------------------------------------- rendering


@cache
def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=False,
        autoescape=False,
    )


def render_crate(ir: RegisterMapIR) -> dict[str, str]:
    """Return {relative_path: file_text} for the crate (no disk I/O)."""
    ctx = build_context(ir)
    env = _env()
    manifest_ctx = {
        "chip_id": ir.chip_id,
        "vendor": ctx["vendor"],
        "part_number": ctx["part_number"].replace('"', "'"),
    }
    return {
        "Cargo.toml": env.get_template("crate_Cargo.toml.j2").render(**manifest_ctx),
        "src/regs.rs": env.get_template("regs.rs.j2").render(**ctx),
        "src/lib.rs": env.get_template("lib.rs.j2").render(**ctx),
        "tests/bus_sim.rs": env.get_template("bus_sim.rs.j2").render(**ctx),
    }


def generate_crate(ir: RegisterMapIR, crate_dir: Path) -> None:
    """Write the crate for `ir` into `crate_dir` (idempotent; overwrites generated files)."""
    for rel, text in render_crate(ir).items():
        path = crate_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, text)


def write_workspace(workspace_dir: Path, members: list[str]) -> None:
    """Write the root `Cargo.toml` listing every passing chip crate."""
    workspace_dir.mkdir(parents=True, exist_ok=True)
    text = _env().get_template("workspace_Cargo.toml.j2").render(members=sorted(set(members)))
    atomic_write_text(workspace_dir / "Cargo.toml", text)
