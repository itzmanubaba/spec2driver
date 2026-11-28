"""Deterministic RepairPatch application and failure localization for the Stage 4 healer (spec 05 §3)."""

from __future__ import annotations

from typing import Any

from spec2driver.models import RegisterMapIR, RepairPatch, VerificationFailure

MAX_REPAIR_PAGES = 3


def localize_pages(
    ir: RegisterMapIR, failures: list[VerificationFailure], page_count: int, *, max_pages: int = MAX_REPAIR_PAGES
) -> list[int]:
    """Pick up to `max_pages` 1-indexed pages: each failing source page first, then ±1 neighbours."""
    seeds: list[int] = []
    for failure in failures:
        page = failure.source_page
        if page is None and failure.register_name:
            reg = next((r for r in ir.registers if r.name == failure.register_name), None)
            page = reg.source_page if reg else None
        if page is not None and 1 <= page <= page_count and page not in seeds:
            seeds.append(page)
    if not seeds:
        fallback = sorted({r.source_page for r in ir.registers if 1 <= r.source_page <= page_count})
        seeds = fallback[:1]
    chosen: list[int] = []
    for page in seeds:
        if len(chosen) >= max_pages:
            break
        chosen.append(page)
    for page in seeds:
        for neighbour in (page + 1, page - 1):
            if len(chosen) >= max_pages:
                break
            if 1 <= neighbour <= page_count and neighbour not in chosen:
                chosen.append(neighbour)
    return sorted(chosen)


def ir_slice(ir: RegisterMapIR, failures: list[VerificationFailure]) -> dict[str, Any]:
    """Compact JSON slice: only affected registers, plus bus, chip_id_check and init_sequence."""
    names = {f.register_name for f in failures if f.register_name}
    affected = [r for r in ir.registers if r.name in names]
    if not affected:
        affected = list(ir.registers)
    return {
        "chip_id": ir.chip_id,
        "bus": ir.bus.model_dump(),
        "chip_id_check": ir.chip_id_check.model_dump() if ir.chip_id_check else None,
        "init_sequence": [s.model_dump() for s in ir.init_sequence],
        "affected_registers": [r.model_dump() for r in affected],
    }


def apply_patch(ir: RegisterMapIR, patch: RepairPatch) -> RegisterMapIR:
    """Apply a RepairPatch: delete by address, upsert by address (or name), replace bus/chip-id/init if given."""
    data = ir.model_dump()
    deletes = {int(a, 16) for a in patch.delete_register_addresses}
    registers = [r for r in data["registers"] if int(r["address"], 16) not in deletes]
    for upsert in patch.upsert_registers:
        new = upsert.model_dump()
        addr = int(new["address"], 16)
        idx = next((i for i, r in enumerate(registers) if int(r["address"], 16) == addr), None)
        if idx is None:
            idx = next((i for i, r in enumerate(registers) if r["name"] == new["name"]), None)
        if idx is None:
            registers.append(new)
        else:
            registers[idx] = new
    registers.sort(key=lambda r: int(r["address"], 16))
    data["registers"] = registers
    if patch.updated_bus is not None:
        data["bus"] = patch.updated_bus.model_dump()
    if patch.updated_chip_id_check is not None:
        data["chip_id_check"] = patch.updated_chip_id_check.model_dump()
    if patch.updated_init_sequence is not None:
        data["init_sequence"] = [s.model_dump() for s in patch.updated_init_sequence]
    return RegisterMapIR.model_validate(data)
