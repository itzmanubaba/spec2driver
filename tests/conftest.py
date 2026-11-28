from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sample_ir() -> dict[str, Any]:
    return {
        "chip_id": "demo_sensor",
        "part_number": "DEMO1",
        "vendor": "Example Semi",
        "bus": {
            "protocol": "i2c",
            "i2c_addresses": ["0x76", "0x77"],
            "spi_read_mask": None,
            "address_bits": 8,
            "register_width_bits": 8,
            "byte_order": "big",
        },
        "chip_id_check": {"register_address": "0xD0", "expected_value": "0x60", "source_page": 27},
        "registers": [
            {
                "name": "ID",
                "address": "0xD0",
                "width_bits": 8,
                "access": "RO",
                "reset_value": "0x60",
                "source_page": 27,
                "description": "Chip identification number",
                "fields": [],
            },
            {
                "name": "CTRL_MEAS",
                "address": "0xF4",
                "width_bits": 8,
                "access": "RW",
                "reset_value": "0x00",
                "source_page": 29,
                "description": "Measurement control",
                "fields": [
                    {"name": "osrs_t", "msb": 7, "lsb": 5, "access": "RW", "description": "Temp oversampling"},
                    {"name": "osrs_p", "msb": 4, "lsb": 2, "access": "RW", "description": "Press oversampling"},
                    {"name": "mode", "msb": 1, "lsb": 0, "access": "RW", "description": "Power mode"},
                ],
            },
        ],
        "init_sequence": [
            {"op": "read_expect", "register_address": "0xD0", "value": "0x60", "source_page": 27},
            {"op": "write", "register_address": "0xF4", "value": "0x27", "source_page": 29},
        ],
    }


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def sample_ir_dict() -> dict[str, Any]:
    return copy.deepcopy(_sample_ir())


@pytest.fixture
def sample_samples() -> dict[str, dict[str, Any]]:
    ir = _sample_ir()
    reg = copy.deepcopy(ir["registers"][1])
    return {
        "RegisterMapIR": ir,
        "TriageWindowResult": {
            "pages": [
                {"page_number": 1, "tags": ["irrelevant"], "reason": "cover page"},
                {"page_number": 27, "tags": ["register_map", "bitfield_detail"], "reason": "memory map"},
            ]
        },
        "RepairPatch": {
            "diagnosis": "CTRL_MEAS bitfield osrs_t overlapped osrs_p; fixed spans from page 29.",
            "upsert_registers": [reg],
            "delete_register_addresses": ["0xF6"],
            "updated_bus": None,
            "updated_chip_id_check": None,
            "updated_init_sequence": None,
        },
        "TraceRecord": {
            "timestamp_utc": "2026-11-28T12:00:00Z",
            "call_id": "c-1",
            "chip_id": "bme280",
            "stage": "extract",
            "model": "muse-ember-1.0",
            "reasoning_effort": "low",
            "ingest_mode": "png",
            "pages": [27, 28],
            "preflight_input_tokens": 9000,
            "input_tokens": 9012,
            "cached_tokens": 4096,
            "output_tokens": 1500,
            "reasoning_tokens": 300,
            "pricing_tier": "standard_le_200k",
            "cost_usd": 0.0012,
            "cumulative_spend_usd": 0.0012,
            "latency_ms": 4200,
            "status": "ok",
            "prompt_preview": "developer prefix ...",
            "response_preview": "{\"chip_id\": ...",
        },
        "BenchmarkReport": {
            "generated_at_utc": "2026-11-28T12:00:00Z",
            "corpus_summary": {
                "total_chips": 1,
                "total_pdf_pages": 50,
                "kept_pages_after_triage": 10,
                "pages_dropped_pct": 80.0,
                "gate1a_pass_count": 1,
                "gate1b_pass_count": 1,
                "gate2_pass_count": 1,
                "healed_chips_count": 0,
                "failed_chips": [],
            },
            "gate3_ground_truth": {
                "macro_avg": {
                    "register_precision": 1.0,
                    "register_recall": 1.0,
                    "register_f1": 1.0,
                    "reset_value_accuracy": 1.0,
                    "access_mode_accuracy": 1.0,
                    "bitfield_span_f1": 1.0,
                },
                "per_chip": [
                    {
                        "chip_id": "bme280",
                        "gt_registers": 2,
                        "pred_registers": 2,
                        "matched_registers": 2,
                        "register_precision": 1.0,
                        "register_recall": 1.0,
                        "register_f1": 1.0,
                        "reset_value_accuracy": 1.0,
                        "access_mode_accuracy": 1.0,
                        "bitfield_span_f1": 1.0,
                    }
                ],
            },
            "ablation": None,
            "spend_summary": {
                "total_calls": 1,
                "total_input_tokens": 9012,
                "total_cached_tokens": 4096,
                "cache_hit_pct": 45.45,
                "total_output_tokens": 1500,
                "total_reasoning_tokens": 300,
                "calls_over_200k": 0,
                "total_cost_usd": 0.0012,
                "hard_cap_usd": 8.5,
            },
        },
    }
