from __future__ import annotations

import copy
import json
from typing import Any

import jsonschema
import pytest
from pydantic import BaseModel, ValidationError

from spec2driver.config import load_settings, parse_env_file
from spec2driver.models import (
    SCHEMA_FILES,
    SCHEMA_MODELS,
    RegisterMapIR,
    RepairPatch,
    TriageResult,
    VerifyReport,
    load_schema,
)


@pytest.mark.parametrize("title", sorted(SCHEMA_FILES))
def test_schema_files_are_valid_draft_2020_12(title: str) -> None:
    jsonschema.Draft202012Validator.check_schema(load_schema(title))


@pytest.mark.parametrize("title", sorted(SCHEMA_FILES))
def test_sample_roundtrips_through_model_and_schema(title: str, sample_samples: dict[str, Any]) -> None:
    sample = sample_samples[title]
    schema = load_schema(title)
    jsonschema.validate(sample, schema)
    model = SCHEMA_MODELS[title].model_validate(sample)
    dumped = json.loads(model.model_dump_json())
    assert dumped == sample
    jsonschema.validate(dumped, schema)


def _model_props(model: type[BaseModel]) -> set[str]:
    return set(model.model_fields)


@pytest.mark.parametrize("title", sorted(SCHEMA_FILES))
def test_model_top_level_fields_match_schema(title: str) -> None:
    schema = load_schema(title)
    model = SCHEMA_MODELS[title]
    assert _model_props(model) == set(schema["properties"])
    assert set(schema["required"]) <= _model_props(model)


@pytest.mark.parametrize("title", sorted(SCHEMA_FILES))
def test_extra_keys_rejected_by_both(title: str, sample_samples: dict[str, Any]) -> None:
    sample = copy.deepcopy(sample_samples[title])
    sample["unexpected_key"] = 1
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(sample, load_schema(title))
    with pytest.raises(ValidationError):
        SCHEMA_MODELS[title].model_validate(sample)


@pytest.mark.parametrize(
    ("path", "bad_value"),
    [
        (("chip_id",), "BME280"),
        (("bus", "protocol"), "uart"),
        (("bus", "i2c_addresses"), ["0x7"]),
        (("bus", "address_bits"), 12),
        (("bus", "register_width_bits"), 24),
        (("registers",), []),
        (("registers", 0, "name"), "ctrl_meas"),
        (("registers", 0, "address"), "D0"),
        (("registers", 0, "access"), "R/W"),
        (("registers", 0, "source_page"), 0),
        (("registers", 1, "fields", 0, "name"), "OSRS_T"),
        (("registers", 1, "fields", 0, "msb"), 32),
        (("init_sequence", 0, "op"), "poke"),
        (("chip_id_check", "expected_value"), "60"),
    ],
)
def test_invalid_ir_rejected_by_both(sample_ir_dict: dict[str, Any], path: tuple[Any, ...], bad_value: Any) -> None:
    target: Any = sample_ir_dict
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = bad_value
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(sample_ir_dict, load_schema("RegisterMapIR"))
    with pytest.raises(ValidationError):
        RegisterMapIR.model_validate(sample_ir_dict)


def test_nullable_fields_accept_none(sample_ir_dict: dict[str, Any]) -> None:
    sample_ir_dict["chip_id_check"] = None
    sample_ir_dict["registers"][0]["reset_value"] = None
    ir = RegisterMapIR.model_validate(sample_ir_dict)
    jsonschema.validate(sample_ir_dict, load_schema("RegisterMapIR"))
    assert ir.chip_id_check is None
    assert ir.registers[0].reset_value is None


def test_register_lookup_by_address(sample_ir_dict: dict[str, Any]) -> None:
    ir = RegisterMapIR.model_validate(sample_ir_dict)
    reg = ir.register_by_address("0xf4")
    assert reg is not None and reg.name == "CTRL_MEAS"
    assert ir.register_by_address(0xD0) is not None
    assert ir.register_by_address("0x00") is None


def test_repair_patch_all_nulls_valid(sample_samples: dict[str, Any]) -> None:
    patch = RepairPatch.model_validate(sample_samples["RepairPatch"])
    assert patch.updated_bus is None and patch.updated_init_sequence is None


def test_triage_result_checkpoint_model() -> None:
    tr = TriageResult.model_validate(
        {
            "chip_id": "bme280",
            "page_count": 3,
            "pages": [{"page_number": 2, "tags": ["register_map"], "reason": "map"}],
            "kept_pages": [2],
        }
    )
    assert tr.kept_pages == [2] and tr.fallback_used is False


def test_verify_report_all_passed() -> None:
    ok = VerifyReport(chip_id="x", gate1a_pass=True, gate1b_pass=True, gate2_pass=True)
    bad = VerifyReport(chip_id="x", gate1a_pass=True, gate1b_pass=False, gate2_pass=True)
    assert ok.all_passed and not bad.all_passed


def test_env_parser_and_placeholder_key(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.delenv("SPEC2DRIVER_HARD_CAP_USD", raising=False)
    monkeypatch.delenv("SPEC2DRIVER_INGEST_MODE", raising=False)
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    (tmp_path / ".env").write_text(
        "# comment\nMODEL_API_KEY=your_meta_model_api_key_here\nSPEC2DRIVER_INGEST_MODE='pdf'\n"
    )
    assert parse_env_file(tmp_path / ".env")["SPEC2DRIVER_INGEST_MODE"] == "pdf"
    settings = load_settings(tmp_path)
    assert settings.model_api_key is None and not settings.has_api_key
    assert settings.ingest_mode == "pdf"
    assert settings.hard_cap_usd == 8.50
    assert settings.cargo_target_dir == tmp_path / "work/cargo_target"


def test_env_parser_does_not_search_parent_dirs(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    (tmp_path / ".env").write_text("MODEL_API_KEY=parent-secret\n")
    child = tmp_path / "child"
    child.mkdir()
    assert load_settings(child).model_api_key is None


def test_hard_cap_cannot_exceed_safety_limit(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SPEC2DRIVER_HARD_CAP_USD", "9.99")
    with pytest.raises(ValueError):
        load_settings(tmp_path)


def test_muse_api_key_alias(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.delenv("MUSE_API_KEY", raising=False)
    (tmp_path / ".env").write_text('MUSE_API_KEY="abc123"\n')
    assert load_settings(tmp_path).model_api_key == "abc123"
    (tmp_path / ".env").write_text('MUSE_API_KEY="abc123"\nMODEL_API_KEY=preferred\n')
    assert load_settings(tmp_path).model_api_key == "preferred"
