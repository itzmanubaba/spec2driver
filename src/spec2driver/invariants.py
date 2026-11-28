"""Gate 1a — static IR invariants (spec 05 §1). Pure, offline, no cargo.

`check_ir` never raises on a schema-valid IR; it returns every violation it finds as a
`VerificationFailure(gate="gate1a", ...)` whose `error_text` starts with a stable `[code]` tag, and
whose `register_name` / `source_page` point the Stage 4 healer at the page to re-read.
"""

from __future__ import annotations

from collections import defaultdict

from spec2driver.models import Register, RegisterMapIR, VerificationFailure

I2C_MIN_ADDR = 0x08
I2C_MAX_ADDR = 0x77
DEFAULT_SPI_READ_MASK = 0x80

# Field access must be no more permissive than its register's access.
_ALLOWED_FIELD_ACCESS = {"RO": {"RO"}, "WO": {"WO"}, "RW": {"RO", "WO", "RW"}}


def _fail(code: str, text: str, register: Register | None = None, page: int | None = None) -> VerificationFailure:
    return VerificationFailure(
        gate="gate1a",
        register_name=register.name if register is not None else None,
        source_page=page if page is not None else (register.source_page if register is not None else None),
        error_text=f"[{code}] {text}",
    )


def _check_registers(ir: RegisterMapIR) -> list[VerificationFailure]:
    out: list[VerificationFailure] = []
    addr_limit = 1 << ir.bus.address_bits
    by_addr: dict[int, list[Register]] = defaultdict(list)
    by_name: dict[str, list[Register]] = defaultdict(list)
    for reg in ir.registers:
        by_addr[reg.address_int].append(reg)
        by_name[reg.name].append(reg)

    for addr, regs in by_addr.items():
        if len(regs) > 1:
            names = ", ".join(r.name for r in regs)
            for reg in regs[1:]:
                out.append(_fail("duplicate_address", f"address 0x{addr:X} is used by multiple registers: {names}", reg))
    for name, regs in by_name.items():
        if len(regs) > 1:
            addrs = ", ".join(r.address for r in regs)
            for reg in regs[1:]:
                out.append(_fail("duplicate_name", f"register name {name} is used at multiple addresses: {addrs}", reg))

    for reg in ir.registers:
        width = reg.width_bits
        if reg.address_int >= addr_limit:
            out.append(_fail("address_overflow",
                             f"{reg.name} address {reg.address} does not fit in {ir.bus.address_bits}-bit bus addresses",
                             reg))
        if reg.reset_value is not None and int(reg.reset_value, 16) >= (1 << width):
            out.append(_fail("reset_overflow",
                             f"{reg.name} reset value {reg.reset_value} does not fit in {width} bits", reg))
        seen: dict[str, int] = {}
        spans: list[tuple[str, int]] = []
        for field in reg.fields:
            if field.name in seen:
                out.append(_fail("duplicate_field", f"{reg.name} has duplicate field name {field.name!r}", reg))
            seen[field.name] = seen.get(field.name, 0) + 1
            if field.lsb > field.msb:
                out.append(_fail("lsb_gt_msb", f"{reg.name}.{field.name}: lsb {field.lsb} > msb {field.msb}", reg))
                continue
            if field.msb >= width:
                out.append(_fail("field_width_overflow",
                                 f"{reg.name}.{field.name}: msb {field.msb} >= register width {width}", reg))
                continue
            if field.access not in _ALLOWED_FIELD_ACCESS[reg.access]:
                out.append(_fail("field_access_mismatch",
                                 f"{reg.name}.{field.name}: field access {field.access} is not allowed in a "
                                 f"{reg.access} register", reg))
            mask = ((1 << (field.msb - field.lsb + 1)) - 1) << field.lsb
            for other_name, other_mask in spans:
                if mask & other_mask:
                    out.append(_fail("field_overlap",
                                     f"{reg.name}: fields {other_name!r} and {field.name!r} overlap "
                                     f"(bits 0x{mask & other_mask:X})", reg))
            spans.append((field.name, mask))
    return out


def _check_chip_id(ir: RegisterMapIR) -> list[VerificationFailure]:
    cid = ir.chip_id_check
    if cid is None:
        return []
    out: list[VerificationFailure] = []
    addr = int(cid.register_address, 16)
    reg = ir.register_by_address(addr)
    if reg is None:
        out.append(_fail("chip_id_register_missing",
                         f"chip_id_check register {cid.register_address} is not in registers", page=cid.source_page))
        if int(cid.expected_value, 16) >= (1 << ir.bus.register_width_bits):
            out.append(_fail("chip_id_value_overflow",
                             f"chip_id_check expected value {cid.expected_value} does not fit in "
                             f"{ir.bus.register_width_bits} bits", page=cid.source_page))
        return out
    if reg.access == "WO":
        out.append(_fail("chip_id_register_write_only",
                         f"chip_id_check register {reg.name} is write-only and cannot be read", reg, cid.source_page))
    if int(cid.expected_value, 16) >= (1 << reg.width_bits):
        out.append(_fail("chip_id_value_overflow",
                         f"chip_id_check expected value {cid.expected_value} does not fit in {reg.name} "
                         f"({reg.width_bits} bits)", reg, cid.source_page))
    return out


def _check_init(ir: RegisterMapIR) -> list[VerificationFailure]:
    out: list[VerificationFailure] = []
    for i, step in enumerate(ir.init_sequence):
        reg = ir.register_by_address(step.register_address)
        where = f"init_sequence[{i}] {step.op} {step.register_address}"
        if reg is None:
            out.append(_fail("init_unknown_register", f"{where}: register is not in registers", page=step.source_page))
            continue
        if step.op == "write" and reg.access == "RO":
            out.append(_fail("init_write_read_only", f"{where}: writes read-only register {reg.name}", reg,
                             step.source_page))
        if step.op == "read_expect" and reg.access == "WO":
            out.append(_fail("init_read_write_only", f"{where}: reads write-only register {reg.name}", reg,
                             step.source_page))
        if int(step.value, 16) >= (1 << reg.width_bits):
            out.append(_fail("init_value_overflow",
                             f"{where}: value {step.value} does not fit in {reg.name} ({reg.width_bits} bits)", reg,
                             step.source_page))
    return out


def _check_bus(ir: RegisterMapIR) -> list[VerificationFailure]:
    bus = ir.bus
    out: list[VerificationFailure] = []
    if bus.protocol == "i2c":
        if not bus.i2c_addresses:
            out.append(_fail("i2c_no_address", "i2c protocol but bus.i2c_addresses is empty"))
        seen: set[int] = set()
        for text in bus.i2c_addresses:
            a = int(text, 16)
            if not I2C_MIN_ADDR <= a <= I2C_MAX_ADDR:
                out.append(_fail("i2c_address_invalid",
                                 f"7-bit I2C address {text} is outside 0x{I2C_MIN_ADDR:02X}..0x{I2C_MAX_ADDR:02X}"))
            if a in seen:
                out.append(_fail("i2c_address_duplicate", f"I2C address {text} is listed more than once"))
            seen.add(a)
        return out

    mask = int(bus.spi_read_mask, 16) if bus.spi_read_mask else DEFAULT_SPI_READ_MASK
    if mask == 0:
        out.append(_fail("spi_read_mask_zero", "spi_read_mask is 0x00, so reads and writes are indistinguishable"))
        return out
    # The R/W flag is applied to the first (most significant) address byte. Two registers whose
    # addresses differ only in those flag bits would alias on the wire.
    shift = bus.address_bits - 8
    wire: dict[int, Register] = {}
    for reg in ir.registers:
        key = reg.address_int & ~(mask << shift)
        prev = wire.get(key)
        if prev is not None and prev.address_int != reg.address_int:
            out.append(_fail("spi_address_alias",
                             f"{prev.name} ({prev.address}) and {reg.name} ({reg.address}) alias once the SPI "
                             f"read/write mask 0x{mask:02X} is applied", reg))
        wire.setdefault(key, reg)
    return out


def check_ir(ir: RegisterMapIR) -> list[VerificationFailure]:
    """Run every Gate 1a invariant; an empty list means the IR is statically sound."""
    return [*_check_bus(ir), *_check_registers(ir), *_check_chip_id(ir), *_check_init(ir)]
