"""Gate 1a — static RegisterMapIR invariants (Spec 05 §1).

Pure Python, zero API spend. Every failure is a `VerificationFailure(gate="gate1a")` carrying the offending
register name and datasheet page so the Stage 4 healer can localize its repair crop.
"""

from __future__ import annotations

from collections import defaultdict

from spec2driver.models import RegisterMapIR, VerificationFailure

# Valid 7-bit I2C target addresses (0x00-0x07 and 0x78-0x7F are reserved by the I2C spec).
I2C_MIN_ADDR = 0x08
I2C_MAX_ADDR = 0x77


def _fail(
    error_text: str, register_name: str | None = None, source_page: int | None = None
) -> VerificationFailure:
    return VerificationFailure(
        gate="gate1a", register_name=register_name, source_page=source_page, error_text=error_text
    )


def _max_for_bits(bits: int) -> int:
    return (1 << bits) - 1


def check_ir(ir: RegisterMapIR) -> list[VerificationFailure]:
    """Return every static invariant violation in `ir` (empty list == Gate 1a pass)."""
    failures: list[VerificationFailure] = []
    bus = ir.bus
    addr_max = _max_for_bits(bus.address_bits)

    # ---- bus
    if bus.protocol == "i2c":
        if not bus.i2c_addresses:
            failures.append(_fail("bus.protocol is i2c but bus.i2c_addresses is empty"))
        for i2c_addr in bus.i2c_addresses:
            v = int(i2c_addr, 16)
            if not (I2C_MIN_ADDR <= v <= I2C_MAX_ADDR):
                failures.append(_fail(f"I2C address {i2c_addr} outside valid 7-bit range 0x08..0x77"))

    # ---- registers: duplicates
    by_name: dict[str, list[int]] = defaultdict(list)
    by_addr: dict[int, list[str]] = defaultdict(list)
    for reg in ir.registers:
        by_name[reg.name].append(reg.address_int)
        by_addr[reg.address_int].append(reg.name)
    for name, addrs in by_name.items():
        if len(addrs) > 1:
            page = next(r.source_page for r in ir.registers if r.name == name)
            failures.append(
                _fail(f"duplicate register name {name} (addresses {[hex(a) for a in addrs]})", name, page)
            )
    for addr, names in by_addr.items():
        if len(names) > 1:
            page = next(r.source_page for r in ir.registers if r.address_int == addr)
            failures.append(
                _fail(f"duplicate register address {addr:#04x} shared by {', '.join(names)}", names[0], page)
            )

    # ---- per register
    for reg in ir.registers:
        name, page, width = reg.name, reg.source_page, reg.width_bits
        if reg.address_int > addr_max:
            failures.append(
                _fail(
                    f"register {name} address {reg.address} exceeds {bus.address_bits}-bit address space",
                    name,
                    page,
                )
            )
        if reg.reset_value is not None and int(reg.reset_value, 16) > _max_for_bits(width):
            failures.append(
                _fail(
                    f"register {name} reset_value {reg.reset_value} overflows width_bits={width}", name, page
                )
            )
        seen_fields: set[str] = set()
        masks: list[tuple[str, int]] = []
        for f in reg.fields:
            if f.name in seen_fields:
                failures.append(_fail(f"register {name} has duplicate field name {f.name}", name, page))
            seen_fields.add(f.name)
            if f.lsb > f.msb:
                failures.append(
                    _fail(f"register {name} field {f.name} has lsb={f.lsb} > msb={f.msb}", name, page)
                )
                continue
            if f.msb >= width:
                failures.append(
                    _fail(
                        f"register {name} field {f.name} msb={f.msb} does not fit width_bits={width}",
                        name,
                        page,
                    )
                )
                continue
            mask = ((1 << (f.msb - f.lsb + 1)) - 1) << f.lsb
            for other_name, other_mask in masks:
                if mask & other_mask:
                    failures.append(
                        _fail(
                            f"register {name} fields {other_name} and {f.name} overlap "
                            f"(mask {other_mask:#x} & {mask:#x})",
                            name,
                            page,
                        )
                    )
            masks.append((f.name, mask))

    regs_by_addr = {r.address_int: r for r in ir.registers}

    # ---- chip id check
    cic = ir.chip_id_check
    if cic is not None:
        a = int(cic.register_address, 16)
        target = regs_by_addr.get(a)
        if a > addr_max:
            failures.append(
                _fail(
                    f"chip_id_check register {cic.register_address} exceeds address space",
                    None,
                    cic.source_page,
                )
            )
        width = target.width_bits if target else bus.register_width_bits
        if int(cic.expected_value, 16) > _max_for_bits(width):
            failures.append(
                _fail(
                    f"chip_id_check expected_value {cic.expected_value} overflows {width}-bit register",
                    target.name if target else None,
                    cic.source_page,
                )
            )
        if target is not None and target.access == "WO":
            failures.append(
                _fail(f"chip_id_check reads write-only register {target.name}", target.name, cic.source_page)
            )

    # ---- init sequence
    for i, step in enumerate(ir.init_sequence):
        a = int(step.register_address, 16)
        target = regs_by_addr.get(a)
        if a > addr_max:
            failures.append(
                _fail(
                    f"init_sequence[{i}] address {step.register_address} exceeds address space",
                    None,
                    step.source_page,
                )
            )
            continue
        if step.op == "write":
            if target is None:
                failures.append(
                    _fail(
                        f"init_sequence[{i}] writes unknown register {step.register_address}",
                        None,
                        step.source_page,
                    )
                )
                continue
            if target.access == "RO":
                failures.append(
                    _fail(
                        f"init_sequence[{i}] writes read-only register {target.name}",
                        target.name,
                        step.source_page,
                    )
                )
        elif target is not None and target.access == "WO":
            failures.append(
                _fail(
                    f"init_sequence[{i}] read_expect on write-only register {target.name}",
                    target.name,
                    step.source_page,
                )
            )
        width = target.width_bits if target else bus.register_width_bits
        if int(step.value, 16) > _max_for_bits(width):
            failures.append(
                _fail(
                    f"init_sequence[{i}] value {step.value} overflows {width}-bit register",
                    target.name if target else None,
                    step.source_page,
                )
            )

    return failures
