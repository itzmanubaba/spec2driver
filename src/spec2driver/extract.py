"""Stage 2 — cached structured IR extraction at ``reasoning.effort="low"`` + deterministic merger (spec 03).

Pipeline per chip:
1. ``plan_chunks``: kept pages from triage -> chunks of <= ``chunk_size`` pages, with up to 3 ``bus_protocol``
   pages in the first chunk. Every kept page lands in exactly one chunk (tags only identify bus pages).
2. Each chunk is sent with the byte-identical extraction prefix first; on ``ContextBudgetError`` the chunk is
   halved (8 -> 4 -> 2 -> 1). Raw chunk payloads are cached under ``extract_chunks/`` so a partial failure never
   re-pays completed chunks.
3. ``normalize_chunk_ir`` salvages each chunk piece by piece (hex/name/access normalisation, per-register and
   per-field Pydantic validation, dropping only unsalvageable pieces).
4. ``merge_chunk_irs`` merges chunks deterministically and the result is validated as a full ``RegisterMapIR``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from spec2driver import pdf_tools, prompts
from spec2driver.checkpoint import atomic_write_json, load_json, load_model, write_model
from spec2driver.config import MAX_OUTPUT_TOKENS
from spec2driver.ember_client import ContextBudgetError
from spec2driver.models import (
    BitField,
    Bus,
    ChipIdCheck,
    InitStep,
    Register,
    RegisterMapIR,
    TriageResult,
    load_schema,
)
from spec2driver.triage import EmberClientLike, gather_all, response_payload, split_half

log = logging.getLogger(__name__)

CHUNK_SIZE = 8
MAX_BUS_PAGES = 3
EXTRACT_DPI = 150
EXTRACT_EFFORT = "low"
EXTRACT_SCHEMA_NAME = "RegisterMapIR"

Chunk = tuple[list[int], bool, dict[str, Any]]


class ExtractionError(RuntimeError):
    """Stage 2 produced no usable register map."""


# --------------------------------------------------------------------------- scalar normalisation

_HEX_PATTERNS = (
    (re.compile(r"^0x([0-9a-f]+)$"), 16),
    (re.compile(r"^([0-9a-f]+)h$"), 16),
    (re.compile(r"^\$([0-9a-f]+)$"), 16),
    (re.compile(r"^0b([01]+)$"), 2),
    (re.compile(r"^([01]+)b$"), 2),
)


def parse_hex_int(value: Any) -> int | None:
    """Parse ``0xD0`` / ``D0h`` / ``$D0`` / ``0b1101_0000`` / ``11010000b`` / JSON ints. Bare digit strings are
    ambiguous (hex or decimal?) and return None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if not isinstance(value, str):
        return None
    s = re.sub(r"[\s_']", "", value).lower()
    for pattern, base in _HEX_PATTERNS:
        m = pattern.match(s)
        if m:
            return int(m.group(1), base)
    return None


def hex_str(value: int, digits: int = 2) -> str:
    return "0x" + format(value, f"0{digits}X")


def addr_digits(value: int) -> int:
    return 2 if value <= 0xFF else 4 if value <= 0xFFFF else 8


def _norm_hex(value: Any, digits: int | None = None) -> str | None:
    v = parse_hex_int(value)
    if v is None:
        return None
    return hex_str(v, max(digits or 0, addr_digits(v)))


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        m = re.search(r"\d+", value)
        return int(m.group(0)) if m else None
    return None


_RO = {"R", "RO", "R/O", "READ", "READONLY", "RONLY"}
_WO = {"W", "WO", "W/O", "WRITE", "WRITEONLY", "WONLY", "W1S", "WS"}
_RW = {"RW", "R/W", "W/R", "WR", "READWRITE", "READ/WRITE", "R/W1C", "RW1C", "W1C", "R/W1S", "RW1S", "R/C", "RC", "RWC"}


def normalize_access(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = re.sub(r"[\s\-_]", "", value.upper())
    if s in _RO:
        return "RO"
    if s in _WO:
        return "WO"
    if s in _RW:
        return "RW"
    if "R" in s and "W" in s:
        return "RW"
    if s.startswith("R"):
        return "RO"
    if s.startswith("W"):
        return "WO"
    return None


# --------------------------------------------------------------------------- identifier sanitisation

_KEYWORDS_TEXT = (
    "as break const continue crate else enum extern false fn for if impl in let loop match mod move mut pub ref "
    "return self static struct super trait true type unsafe use where while async await dyn abstract become box do "
    "final macro override priv typeof unsized virtual yield try gen"
)
RUST_KEYWORDS = frozenset(_KEYWORDS_TEXT.split(" "))
_BRACKETS_RE = re.compile(r"\[[^\]]*\]|<[^>]*>|\([^)]*\)|\{[^}]*\}")
_CAMEL_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")
_RESERVED_RE = re.compile(r"^(reserved|rsvd|rfu|unused|not_used|n_a)(_?\d+)?$")


def _snake_core(name: Any) -> str:
    raw = str(name or "")
    stripped = _BRACKETS_RE.sub("", raw).strip() or raw
    s = _CAMEL_RE.sub("_", stripped)
    return re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9]+", "_", s)).strip("_")


def sanitize_register_name(name: Any, address: int | None = None) -> str:
    s = _snake_core(name).upper()
    if not s:
        return f"REG_{hex_str(address or 0, addr_digits(address or 0))[2:]}"
    return f"REG_{s}" if s[0].isdigit() else s


def sanitize_field_name(name: Any) -> str:
    s = _snake_core(name).lower()
    if not s:
        return ""
    if s[0].isdigit():
        s = f"r_{s}"
    return f"{s}_" if s in RUST_KEYWORDS else s


def is_reserved_field_name(name: Any) -> bool:
    s = _snake_core(name).lower()
    return not s or bool(_RESERVED_RE.match(s)) or s.startswith("reserved")


def _unique(name: str, seen: set[str]) -> str:
    if name not in seen:
        return name
    base = name.rstrip("_") or name  # "type_" -> "type_2" (sanitizers collapse "__", keep this idempotent)
    n = 2
    while f"{base}_{n}" in seen:
        n += 1
    return f"{base}_{n}"


def _one_line(text: Any) -> str:
    return " ".join(str(text).split()) if isinstance(text, str) else ""


# --------------------------------------------------------------------------- piecewise chunk normalisation


def _snap_page(value: Any, pages: Sequence[int]) -> int:
    """Return ``value`` if it is an attached page, else the nearest attached page (the model mis-cited)."""
    p = _coerce_int(value)
    if p is not None and p in pages:
        return p
    if p is None:
        return pages[0]
    nearest = min(pages, key=lambda q: (abs(q - p), q))
    log.debug("extract: source_page %s not attached %s; snapped to %s", p, list(pages), nearest)
    return nearest


def _width_from_fields(fields: Iterable[dict[str, Any]], default: int) -> int:
    top = max((f["msb"] for f in fields), default=-1)
    if top < 0:
        return default
    return 8 if top <= 7 else 16 if top <= 15 else 32


def _parse_bits(raw: dict[str, Any]) -> tuple[int | None, int | None]:
    msb, lsb = _coerce_int(raw.get("msb")), _coerce_int(raw.get("lsb"))
    if msb is None and lsb is None:
        spec = raw.get("bits", raw.get("bit_range", raw.get("bit")))
        nums = [int(n) for n in re.findall(r"\d+", str(spec))] if spec is not None else []
        if len(nums) == 1:
            msb = lsb = nums[0]
        elif len(nums) >= 2:
            msb, lsb = nums[0], nums[1]
    elif msb is None:
        msb = lsb
    elif lsb is None:
        lsb = msb
    if msb is not None and lsb is not None and msb < lsb:
        msb, lsb = lsb, msb
    return msb, lsb


def normalize_field(raw: Any, register_access: str | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or is_reserved_field_name(raw.get("name")):
        return None
    msb, lsb = _parse_bits(raw)
    access = normalize_access(raw.get("access")) or register_access
    candidate = {
        "name": sanitize_field_name(raw.get("name")),
        "msb": msb,
        "lsb": lsb,
        "access": access,
        "description": _one_line(raw.get("description")),
    }
    try:
        return BitField.model_validate(candidate).model_dump(mode="json")
    except ValidationError:
        log.debug("extract: dropping unsalvageable field %r", raw)
        return None


def normalize_register(raw: Any, pages: Sequence[int], default_width: int = 8) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    address = parse_hex_int(raw.get("address"))
    if address is None:
        log.debug("extract: dropping register without a parseable address %r", raw.get("address"))
        return None
    reg_access = normalize_access(raw.get("access"))
    raw_fields = raw.get("fields") if isinstance(raw.get("fields"), list) else []
    fields: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rf in raw_fields:
        f = normalize_field(rf, reg_access)
        if f is None:
            continue
        f["name"] = _unique(f["name"], seen)
        seen.add(f["name"])
        fields.append(f)
    if reg_access is None and fields:
        kinds = {f["access"] for f in fields}
        reg_access = kinds.pop() if len(kinds) == 1 else "RW"
    width = _coerce_int(raw.get("width_bits"))
    if width not in (8, 16, 32):
        width = _width_from_fields(fields, default_width)
    candidate = {
        "name": sanitize_register_name(raw.get("name"), address),
        "address": hex_str(address, addr_digits(address)),
        "width_bits": width,
        "access": reg_access,
        "reset_value": _norm_hex(raw.get("reset_value"), width // 4),
        "source_page": _snap_page(raw.get("source_page"), pages),
        "description": _one_line(raw.get("description")),
        "fields": fields,
    }
    try:
        return Register.model_validate(candidate).model_dump(mode="json")
    except ValidationError:
        log.debug("extract: dropping unsalvageable register %r", raw)
        return None


def normalize_bus(raw: Any, expected_protocol: str | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    proto_raw = str(raw.get("protocol") or "").lower().replace("²", "2")
    if any(k in proto_raw for k in ("i2c", "iic", "twi", "smbus")):
        protocol: str | None = "i2c"
    elif "spi" in proto_raw:
        protocol = "spi"
    else:
        protocol = expected_protocol if expected_protocol in ("i2c", "spi") else None
    addrs_raw = raw.get("i2c_addresses")
    if not isinstance(addrs_raw, list):
        addrs_raw = [addrs_raw] if addrs_raw is not None else []
    addrs = sorted({v for v in (parse_hex_int(a) for a in addrs_raw) if v is not None and v <= 0xFF})
    mask = parse_hex_int(raw.get("spi_read_mask"))
    address_bits = _coerce_int(raw.get("address_bits"))
    reg_width = _coerce_int(raw.get("register_width_bits"))
    order = str(raw.get("byte_order") or "").lower()
    candidate = {
        "protocol": protocol,
        "i2c_addresses": [hex_str(a, 2) for a in addrs],
        "spi_read_mask": hex_str(mask, 2) if mask is not None and mask <= 0xFF else None,
        "address_bits": address_bits if address_bits in (8, 16) else 8,
        "register_width_bits": reg_width if reg_width in (8, 16, 32) else 8,
        "byte_order": "little" if order.startswith(("little", "lsb", "le")) else "big",
    }
    try:
        return Bus.model_validate(candidate).model_dump(mode="json")
    except ValidationError:
        return None


def normalize_chip_id_check(raw: Any, pages: Sequence[int]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    candidate = {
        "register_address": _norm_hex(raw.get("register_address")),
        "expected_value": _norm_hex(raw.get("expected_value")),
        "source_page": _snap_page(raw.get("source_page"), pages),
    }
    try:
        return ChipIdCheck.model_validate(candidate).model_dump(mode="json")
    except ValidationError:
        return None


_WRITE_OPS = {"write", "w", "set", "write_reg", "write_register"}
_READ_OPS = {"read_expect", "read", "expect", "check", "verify", "read_check", "read_verify"}


def normalize_init_step(raw: Any, pages: Sequence[int]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    op = re.sub(r"[\s\-]+", "_", str(raw.get("op") or "").strip().lower())
    op = "write" if op in _WRITE_OPS else "read_expect" if op in _READ_OPS else op
    candidate = {
        "op": op,
        "register_address": _norm_hex(raw.get("register_address")),
        "value": _norm_hex(raw.get("value")),
        "source_page": _snap_page(raw.get("source_page"), pages),
    }
    try:
        return InitStep.model_validate(candidate).model_dump(mode="json")
    except ValidationError:
        return None


def normalize_chunk_ir(
    raw: Any,
    *,
    chip_id: str,
    part_number: str,
    vendor: str,
    pages: Sequence[int],
    expected_protocol: str | None = None,
) -> dict[str, Any]:
    """Salvage one chunk response piece by piece. The result is NOT a full RegisterMapIR (it may have no
    registers or no bus); ``bus``/``chip_id_check`` are None when absent or invalid. Idempotent."""
    if not pages:
        raise ValueError("chunk pages must not be empty")
    data = raw if isinstance(raw, dict) else {}
    bus = normalize_bus(data.get("bus"), expected_protocol)
    default_width = bus["register_width_bits"] if bus else 8
    regs_raw = data.get("registers") if isinstance(data.get("registers"), list) else []
    registers = [r for r in (normalize_register(x, pages, default_width) for x in regs_raw) if r is not None]
    if len(registers) < len(regs_raw):
        log.info("extract: %s pages %s dropped %d unsalvageable register(s)", chip_id, list(pages),
                 len(regs_raw) - len(registers))
    init_raw = data.get("init_sequence") if isinstance(data.get("init_sequence"), list) else []
    return {
        "chip_id": chip_id,
        "part_number": part_number,
        "vendor": vendor,
        "bus": bus,
        "chip_id_check": normalize_chip_id_check(data.get("chip_id_check"), pages),
        "registers": registers,
        "init_sequence": [s for s in (normalize_init_step(x, pages) for x in init_raw) if s is not None],
    }


# --------------------------------------------------------------------------- deterministic merger


def _richness(reg: dict[str, Any]) -> tuple[bool, int, bool, int]:
    return (bool(reg["fields"]), len(reg["fields"]), reg["reset_value"] is not None, len(reg["description"]))


def _pad_value(value: str, width_bits: int | None) -> str:
    v = int(value, 16)
    return hex_str(v, max(addr_digits(v), (width_bits or 8) // 4))


def _default_bus(expected_protocol: str | None) -> dict[str, Any]:
    protocol = expected_protocol if expected_protocol in ("i2c", "spi") else "i2c"
    return {
        "protocol": protocol,
        "i2c_addresses": [],
        "spi_read_mask": "0x80" if protocol == "spi" else None,
        "address_bits": 8,
        "register_width_bits": 8,
        "byte_order": "big",
    }


def merge_chunk_irs(
    chip_id: str,
    part_number: str,
    vendor: str,
    chunks: Sequence[tuple[Sequence[int], bool, Any]],
    *,
    expected_protocol: str | None = None,
) -> tuple[RegisterMapIR, list[dict[str, Any]]]:
    """Merge per-chunk raw IR dicts deterministically (spec 03 §3); returns (ir, merge_conflicts)."""
    conflicts: list[dict[str, Any]] = []
    norm = [
        (
            list(pages),
            has_bus,
            normalize_chunk_ir(
                raw,
                chip_id=chip_id,
                part_number=part_number,
                vendor=vendor,
                pages=list(pages),
                expected_protocol=expected_protocol,
            ),
        )
        for pages, has_bus, raw in chunks
    ]

    # -- bus: prefer a chunk that contained bus_protocol pages, then chunk order.
    buses = sorted(
        ((not has_bus, idx, n["bus"]) for idx, (_, has_bus, n) in enumerate(norm) if n["bus"] is not None),
        key=lambda t: (t[0], t[1]),
    )
    if buses:
        bus = dict(buses[0][2])
        for _, idx, other in buses[1:]:
            if other["protocol"] != bus["protocol"]:
                conflicts.append({"kind": "bus_protocol", "kept": bus["protocol"], "discarded": other["protocol"],
                                  "discarded_chunk_pages": norm[idx][0]})
        if bus["protocol"] == "i2c":
            union = {int(a, 16) for _, _, b in buses if b["protocol"] == "i2c" for a in b["i2c_addresses"]}
            bus["i2c_addresses"] = [hex_str(a, 2) for a in sorted(union)]
    else:
        bus = _default_bus(expected_protocol)
        conflicts.append({"kind": "bus_missing", "detail": "no chunk produced a valid bus; synthesized default",
                          "kept": bus["protocol"]})
    if expected_protocol in ("i2c", "spi") and bus["protocol"] != expected_protocol:
        conflicts.append({"kind": "bus_protocol", "kept": bus["protocol"], "expected": expected_protocol})

    # -- registers grouped by integer address; richest entry wins, ties -> earliest chunk/position.
    groups: dict[int, list[tuple[int, int, dict[str, Any]]]] = {}
    for ci, (_, _, n) in enumerate(norm):
        for ri, reg in enumerate(n["registers"]):
            groups.setdefault(int(reg["address"], 16), []).append((ci, ri, reg))
    merged: list[dict[str, Any]] = []
    for address in sorted(groups):
        cands = sorted(groups[address], key=lambda t: (tuple(-int(x) for x in _richness(t[2])), t[0], t[1]))
        winner = dict(cands[0][2])
        for _, _, other in cands[1:]:
            for key in ("width_bits", "access"):
                if other[key] != winner[key]:
                    conflicts.append({
                        "kind": key,
                        "address": winner["address"],
                        "kept": winner[key],
                        "discarded": other[key],
                        "kept_name": winner["name"],
                        "discarded_name": other["name"],
                        "kept_source_page": winner["source_page"],
                        "discarded_source_page": other["source_page"],
                    })
            if other["reset_value"] is not None and other["width_bits"] == winner["width_bits"]:
                if winner["reset_value"] is None:
                    winner["reset_value"] = other["reset_value"]
                elif int(other["reset_value"], 16) != int(winner["reset_value"], 16):
                    conflicts.append({
                        "kind": "reset_value",
                        "address": winner["address"],
                        "kept": winner["reset_value"],
                        "discarded": other["reset_value"],
                        "kept_source_page": winner["source_page"],
                        "discarded_source_page": other["source_page"],
                    })
        merged.append(winner)

    seen: set[str] = set()
    for reg in merged:
        name = _unique(reg["name"], seen)
        if name != reg["name"]:
            conflicts.append({"kind": "duplicate_name", "address": reg["address"], "original": reg["name"],
                              "renamed": name})
            reg["name"] = name
        seen.add(name)

    if not merged:
        raise ExtractionError(f"{chip_id}: extraction produced no valid registers across {len(norm)} chunk(s)")

    widths = {int(r["address"], 16): r["width_bits"] for r in merged}

    # -- chip id: first non-null in chunk order. init: concatenated in chunk order, deduplicated.
    chip_id_check = next((dict(n["chip_id_check"]) for _, _, n in norm if n["chip_id_check"] is not None), None)
    if chip_id_check is not None:
        a = int(chip_id_check["register_address"], 16)
        chip_id_check["expected_value"] = _pad_value(chip_id_check["expected_value"], widths.get(a))
    init_sequence: list[dict[str, Any]] = []
    seen_steps: set[tuple[str, int, int]] = set()
    for _, _, n in norm:
        for step in n["init_sequence"]:
            a, v = int(step["register_address"], 16), int(step["value"], 16)
            key = (step["op"], a, v)
            if key in seen_steps:
                continue
            seen_steps.add(key)
            init_sequence.append({**step, "value": _pad_value(step["value"], widths.get(a))})

    ir = RegisterMapIR.model_validate({
        "chip_id": chip_id,
        "part_number": part_number,
        "vendor": vendor,
        "bus": bus,
        "chip_id_check": chip_id_check,
        "registers": merged,
        "init_sequence": init_sequence,
    })
    return ir, conflicts


# --------------------------------------------------------------------------- chunk planning + Stage 2 driver


def _bus_pages(triage: TriageResult) -> set[int]:
    return {p.page_number for p in triage.pages if "bus_protocol" in p.tags}


def plan_chunks(
    triage: TriageResult, chunk_size: int = CHUNK_SIZE, max_bus_pages: int = MAX_BUS_PAGES
) -> list[tuple[list[int], bool]]:
    """Split ``triage.kept_pages`` into ``(pages, has_bus_pages)`` chunks; bus pages (<= 3) go first."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    kept = sorted(set(triage.kept_pages))
    bus_tagged = _bus_pages(triage)
    bus = [p for p in kept if p in bus_tagged][: min(max_bus_pages, chunk_size)]
    rest = [p for p in kept if p not in bus]
    groups: list[list[int]] = []
    if bus:
        fill = chunk_size - len(bus)
        groups.append(sorted(bus + rest[:fill]))
        rest = rest[fill:]
    groups.extend(rest[i : i + chunk_size] for i in range(0, len(rest), chunk_size))
    return [(g, any(p in bus_tagged for p in g)) for g in groups]


async def extract_chip(
    client: EmberClientLike,
    *,
    chip_id: str,
    part_number: str,
    vendor: str,
    expected_protocol: str,
    pdf_path: Path,
    triage: TriageResult,
    work_dir: Path,
    mode: str,
    force: bool = False,
    chunk_size: int = CHUNK_SIZE,
    semaphore: asyncio.Semaphore | None = None,
) -> RegisterMapIR:
    """Run (or resume) Stage 2 for one chip; checkpoints ``ir_raw.json`` + ``merge_conflicts.json``."""
    if mode not in pdf_tools.INGEST_MODES:
        raise ValueError(f"mode must be 'png' or 'pdf', got {mode!r}")
    chip_dir = Path(work_dir) / chip_id
    checkpoint = chip_dir / "ir_raw.json"
    if not force:
        cached = load_model(checkpoint, RegisterMapIR)
        if cached is not None and cached.chip_id == chip_id:
            log.info("extract: %s checkpoint valid, skipping API", chip_id)
            return cached
    if triage.chip_id != chip_id:
        raise ValueError(f"triage result is for {triage.chip_id!r}, not {chip_id!r}")
    plan = plan_chunks(triage, chunk_size)
    if not plan:
        raise ExtractionError(f"{chip_id}: triage kept no pages; nothing to extract")

    prefix = prompts.build_extraction_prefix()
    schema = load_schema(EXTRACT_SCHEMA_NAME)
    bus_tagged = _bus_pages(triage)
    sem = semaphore or contextlib.nullcontext()
    chunk_cache_dir = chip_dir / "extract_chunks"

    async def run_chunk(pages: list[int]) -> list[Chunk]:
        has_bus = any(p in bus_tagged for p in pages)
        cache_path = chunk_cache_dir / f"p{'-'.join(map(str, pages))}.json"
        if not force:
            cached_chunk = load_json(cache_path)
            if (
                isinstance(cached_chunk, dict)
                and cached_chunk.get("pages") == pages
                and isinstance(cached_chunk.get("payload"), dict)
            ):
                return [(pages, has_bus, cached_chunk["payload"])]
        media = await asyncio.to_thread(pdf_tools.build_page_media_blocks, pdf_path, pages, mode, EXTRACT_DPI)
        user = prompts.build_extraction_user_message(
            chip_id=chip_id,
            part_number=part_number,
            vendor=vendor,
            expected_protocol=expected_protocol,
            pages=pages,
            media_blocks=media,
        )
        try:
            async with sem:  # held ONLY around the API call (never across the recursive split)
                response = await client.create_response(
                    chip_id=chip_id,
                    stage="extract",
                    effort=EXTRACT_EFFORT,
                    input=[prefix, user],
                    schema_name=EXTRACT_SCHEMA_NAME,
                    json_schema=schema,
                    max_output_tokens=MAX_OUTPUT_TOKENS["extract"],
                    pages=list(pages),
                    ingest_mode=mode,
                )
        except ContextBudgetError as exc:
            if len(pages) <= 1:
                log.error("extract: single page %s exceeds the pre-flight token guard", pages)
                raise
            left, right = split_half(pages)
            log.warning("extract: chunk %s too large (%s input tokens); halving", pages, exc.input_tokens)
            halves = await gather_all(run_chunk(left), run_chunk(right))
            return [c for half in halves for c in half]
        payload = response_payload(response)
        if not isinstance(payload, dict):
            log.warning("extract: %s pages %s returned no JSON object; chunk ignored", chip_id, pages)
            return [(pages, has_bus, {})]
        atomic_write_json(cache_path, {"pages": pages, "payload": payload})
        return [(pages, has_bus, payload)]

    # Warm the provider's automatic prefix cache with one call before fanning out the rest.
    results = [await run_chunk(plan[0][0])] if plan else []
    results += await gather_all(*(run_chunk(pages) for pages, _ in plan[1:]))
    chunks = [c for r in results for c in r]
    ir, conflicts = merge_chunk_irs(chip_id, part_number, vendor, chunks, expected_protocol=expected_protocol)
    atomic_write_json(chip_dir / "merge_conflicts.json", conflicts)
    write_model(checkpoint, ir)  # written last: its presence marks Stage 2 complete
    return ir
