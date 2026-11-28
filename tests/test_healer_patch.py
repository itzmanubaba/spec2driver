from __future__ import annotations

import copy
from typing import Any

import pytest
from pydantic import ValidationError

from spec2driver.healer_patch import apply_patch, ir_slice, localize_pages
from spec2driver.models import RegisterMapIR, RepairPatch, VerificationFailure


def _patch(**kw: Any) -> RepairPatch:
    base = {
        "diagnosis": "fix",
        "upsert_registers": [],
        "delete_register_addresses": [],
        "updated_bus": None,
        "updated_chip_id_check": None,
        "updated_init_sequence": None,
    }
    base.update(kw)
    return RepairPatch.model_validate(base)


def test_localize_pages_neighbours_and_cap(sample_ir_dict: dict[str, Any]) -> None:
    ir = RegisterMapIR.model_validate(sample_ir_dict)
    f = [VerificationFailure(gate="gate1a", register_name="CTRL_MEAS", source_page=29, error_text="overlap")]
    assert localize_pages(ir, f, 60) == [28, 29, 30]
    assert localize_pages(ir, f, 29) == [28, 29]
    by_name = [VerificationFailure(gate="gate2", register_name="ID", error_text="x")]
    assert localize_pages(ir, by_name, 60) == [26, 27, 28]
    two = [*f, VerificationFailure(gate="gate1a", register_name="ID", source_page=27, error_text="y")]
    assert localize_pages(ir, two, 60) == [27, 29, 30]
    anon = [VerificationFailure(gate="gate1b", error_text="compile error")]
    assert localize_pages(ir, anon, 60) == [26, 27, 28]


def test_ir_slice_only_affected(sample_ir_dict: dict[str, Any]) -> None:
    ir = RegisterMapIR.model_validate(sample_ir_dict)
    s = ir_slice(ir, [VerificationFailure(gate="gate1a", register_name="ID", error_text="x")])
    assert [r["name"] for r in s["affected_registers"]] == ["ID"]
    assert s["bus"]["protocol"] == "i2c" and len(s["init_sequence"]) == 2


def test_apply_patch_upsert_delete_and_updates(sample_ir_dict: dict[str, Any]) -> None:
    ir = RegisterMapIR.model_validate(sample_ir_dict)
    fixed = copy.deepcopy(sample_ir_dict["registers"][1])
    fixed["fields"] = fixed["fields"][:1]
    new_reg = {
        "name": "CONFIG",
        "address": "0xF5",
        "width_bits": 8,
        "access": "RW",
        "reset_value": "0x00",
        "source_page": 30,
        "description": "",
        "fields": [],
    }
    patch = _patch(
        upsert_registers=[fixed, new_reg],
        delete_register_addresses=["0xd0"],
        updated_init_sequence=[
            {"op": "write", "register_address": "0xF4", "value": "0x27", "source_page": 29}
        ],
    )
    out = apply_patch(ir, patch)
    assert [r.address for r in out.registers] == ["0xF4", "0xF5"]
    assert len(out.register_by_address("0xF4").fields) == 1
    assert len(out.init_sequence) == 1
    assert out.chip_id_check == ir.chip_id_check
    assert len(ir.registers) == 2


def test_apply_patch_rejects_deleting_everything(sample_ir_dict: dict[str, Any]) -> None:
    ir = RegisterMapIR.model_validate(sample_ir_dict)
    with pytest.raises(ValidationError):
        apply_patch(ir, _patch(delete_register_addresses=["0xD0", "0xF4"]))
