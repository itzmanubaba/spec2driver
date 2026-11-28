"""Pydantic v2 models mirroring the frozen JSON Schemas in `schemas/`.

Every model forbids extra keys (`additionalProperties: false`). The schema-mirroring models are:
RegisterMapIR, TriageWindowResult, RepairPatch, TraceRecord, BenchmarkReport.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from spec2driver.config import REPO_ROOT

Hex = Annotated[str, StringConstraints(pattern=r"^0x[0-9A-Fa-f]+$")]
HexByte = Annotated[str, StringConstraints(pattern=r"^0x[0-9A-Fa-f]{2}$")]
ChipId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")]
RegName = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]*$")]
FieldName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")]
BitIndex = Annotated[int, Field(ge=0, le=31)]
PageNumber = Annotated[int, Field(ge=1)]
NonNegInt = Annotated[int, Field(ge=0)]

Access = Literal["RO", "WO", "RW"]
Protocol = Literal["i2c", "spi"]
Effort = Literal["minimal", "low", "medium", "high", "xhigh", "max"]
Stage = Literal["smoke", "triage", "extract", "repair", "ablation_baseline"]
TriageTag = Literal["register_map", "bitfield_detail", "bus_protocol", "init_sequence", "irrelevant"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- RegisterMapIR


class Bus(StrictModel):
    protocol: Protocol
    i2c_addresses: list[HexByte]
    spi_read_mask: HexByte | None
    address_bits: Literal[8, 16]
    register_width_bits: Literal[8, 16, 32]
    byte_order: Literal["big", "little"]


class ChipIdCheck(StrictModel):
    register_address: Hex
    expected_value: Hex
    source_page: PageNumber


class BitField(StrictModel):
    name: FieldName
    msb: BitIndex
    lsb: BitIndex
    access: Access
    description: str


class Register(StrictModel):
    name: RegName
    address: Hex
    width_bits: Literal[8, 16, 32]
    access: Access
    reset_value: Hex | None
    source_page: PageNumber
    description: str
    fields: list[BitField]

    @property
    def address_int(self) -> int:
        return int(self.address, 16)


class InitStep(StrictModel):
    op: Literal["write", "read_expect"]
    register_address: Hex
    value: Hex
    source_page: PageNumber


class RegisterMapIR(StrictModel):
    chip_id: ChipId
    part_number: Annotated[str, StringConstraints(min_length=1)]
    vendor: Annotated[str, StringConstraints(min_length=1)]
    bus: Bus
    chip_id_check: ChipIdCheck | None
    registers: Annotated[list[Register], Field(min_length=1)]
    init_sequence: list[InitStep]

    def register_by_address(self, address: str | int) -> Register | None:
        target = int(address, 16) if isinstance(address, str) else address
        for reg in self.registers:
            if reg.address_int == target:
                return reg
        return None


# --------------------------------------------------------------------------- Triage


class TriagePage(StrictModel):
    page_number: PageNumber
    tags: Annotated[list[TriageTag], Field(min_length=1)]
    reason: Annotated[str, StringConstraints(max_length=200)]


class TriageWindowResult(StrictModel):
    """Mirrors schemas/triage_result.schema.json (one model response per page window)."""

    pages: list[TriagePage]


class TriageResult(StrictModel):
    """Merged per-chip Stage 1 checkpoint written to work/<chip_id>/triage.json."""

    chip_id: ChipId
    page_count: NonNegInt
    pages: list[TriagePage]
    kept_pages: list[PageNumber]
    fallback_used: bool = False


# --------------------------------------------------------------------------- RepairPatch


class RepairPatch(StrictModel):
    diagnosis: Annotated[str, StringConstraints(min_length=1)]
    upsert_registers: list[Register]
    delete_register_addresses: list[Hex]
    updated_bus: Bus | None
    updated_chip_id_check: ChipIdCheck | None
    updated_init_sequence: list[InitStep] | None


# --------------------------------------------------------------------------- TraceRecord


class TraceRecord(StrictModel):
    timestamp_utc: str
    call_id: str
    chip_id: str
    stage: Stage
    model: str
    reasoning_effort: Effort
    ingest_mode: Literal["pdf", "png", "text"]
    pages: list[PageNumber]
    preflight_input_tokens: NonNegInt
    input_tokens: NonNegInt
    cached_tokens: NonNegInt
    output_tokens: NonNegInt
    reasoning_tokens: NonNegInt
    pricing_tier: Literal["standard_le_200k", "long_gt_200k"]
    cost_usd: Annotated[float, Field(ge=0)]
    cumulative_spend_usd: Annotated[float, Field(ge=0)]
    latency_ms: NonNegInt
    status: Literal["ok", "error"]
    prompt_preview: str
    response_preview: str


# --------------------------------------------------------------------------- BenchmarkReport


class CorpusSummary(StrictModel):
    total_chips: NonNegInt
    total_pdf_pages: NonNegInt
    kept_pages_after_triage: NonNegInt
    pages_dropped_pct: float
    gate1a_pass_count: NonNegInt
    gate1b_pass_count: NonNegInt
    gate2_pass_count: NonNegInt
    healed_chips_count: NonNegInt
    failed_chips: list[str]


class MacroAvg(StrictModel):
    register_precision: float
    register_recall: float
    register_f1: float
    reset_value_accuracy: float
    access_mode_accuracy: float
    bitfield_span_f1: float


class PerChipScore(StrictModel):
    chip_id: str
    gt_registers: int
    pred_registers: int
    matched_registers: int
    register_precision: float
    register_recall: float
    register_f1: float
    reset_value_accuracy: float
    access_mode_accuracy: float
    bitfield_span_f1: float


class Gate3GroundTruth(StrictModel):
    macro_avg: MacroAvg
    per_chip: list[PerChipScore]


class Ablation(StrictModel):
    chips: list[str]
    baseline_cost_usd: float
    cascade_cost_usd: float
    cost_reduction_x: float
    baseline_register_f1: float
    cascade_register_f1: float
    baseline_bitfield_f1: float
    cascade_bitfield_f1: float
    baseline_wall_s: float
    cascade_wall_s: float


class SpendSummary(StrictModel):
    total_calls: NonNegInt
    total_input_tokens: NonNegInt
    total_cached_tokens: NonNegInt
    cache_hit_pct: float
    total_output_tokens: NonNegInt
    total_reasoning_tokens: NonNegInt
    calls_over_200k: NonNegInt
    total_cost_usd: float
    hard_cap_usd: float


class BenchmarkReport(StrictModel):
    generated_at_utc: str
    corpus_summary: CorpusSummary
    gate3_ground_truth: Gate3GroundTruth
    ablation: Ablation | None
    spend_summary: SpendSummary


# --------------------------------------------------------------------------- Verification (internal)


class VerificationFailure(StrictModel):
    gate: Literal["gate1a", "gate1b", "gate2"]
    register_name: str | None = None
    source_page: PageNumber | None = None
    error_text: str


class VerifyReport(StrictModel):
    chip_id: str
    gate1a_pass: bool
    gate1b_pass: bool
    gate2_pass: bool
    repair_attempts: NonNegInt = 0
    healed_on_attempt: int | None = None
    failures: list[VerificationFailure] = Field(default_factory=list)

    @property
    def all_passed(self) -> bool:
        return self.gate1a_pass and self.gate1b_pass and self.gate2_pass


# --------------------------------------------------------------------------- Schema helpers

SCHEMA_FILES: dict[str, str] = {
    "RegisterMapIR": "register_ir.schema.json",
    "TriageWindowResult": "triage_result.schema.json",
    "RepairPatch": "repair_patch.schema.json",
    "TraceRecord": "trace_record.schema.json",
    "BenchmarkReport": "benchmark_report.schema.json",
}

SCHEMA_MODELS: dict[str, type[StrictModel]] = {
    "RegisterMapIR": RegisterMapIR,
    "TriageWindowResult": TriageWindowResult,
    "RepairPatch": RepairPatch,
    "TraceRecord": TraceRecord,
    "BenchmarkReport": BenchmarkReport,
}


@cache
def _load_schema_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def load_schema(title: str, schemas_dir: Path | None = None) -> dict[str, Any]:
    """Return the frozen JSON Schema dict for a model title (e.g. "RegisterMapIR")."""
    base = schemas_dir or (REPO_ROOT / "schemas")
    data: dict[str, Any] = json.loads(_load_schema_text(base / SCHEMA_FILES[title]))
    return data


def load_schema_text(title: str, schemas_dir: Path | None = None) -> str:
    """Return the exact on-disk bytes of a schema (used for byte-identical cached prompt prefixes)."""
    base = schemas_dir or (REPO_ROOT / "schemas")
    return _load_schema_text(base / SCHEMA_FILES[title])
