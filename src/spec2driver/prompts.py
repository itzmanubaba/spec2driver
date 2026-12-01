"""Byte-identical cached prompt prefixes + dynamic user-message builders (spec 03 §1).

Caching contract: Meta Model API caches repeated *leading* input automatically, so every request is
``[<static developer prefix>, <dynamic user message>]``. The prefix builders below take NO arguments and
interpolate NOTHING dynamic (no chip names, filenames, page numbers, timestamps, run ids or counters);
they are memoised so the very same dict object (and therefore the same bytes) is returned on every call.
All chip-specific content goes into the user message, strictly after the prefix.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from functools import cache
from typing import Any

from pydantic import BaseModel

from spec2driver.models import load_schema_text


def developer_message(text: str) -> dict[str, Any]:
    return {"role": "developer", "content": [{"type": "input_text", "text": text}]}


def user_message(text: str, media_blocks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "input_text", "text": text}, *[dict(b) for b in media_blocks]]}


def prefix_fingerprint(text: str) -> str:
    """SHA-256 hex digest of a prefix text (log it to prove byte-identity across calls)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Rough local token estimate (chars / 4) used only for sizing tests and logs."""
    return len(text) // 4


# --------------------------------------------------------------------------- shared static rule text

_PAGE_LABEL_RULES = """\
PAGE CITATION RULES
- Every attached page is labelled by the caller. In image mode each image is preceded by a text block "Page N:".
  In PDF mode a text block maps every slice page to its original "Page N" label.
- N is the 1-indexed page position inside the ORIGINAL datasheet file. It is the ONLY page numbering you may cite.
- Ignore page numbers printed in the datasheet footer/header, section numbers, figure numbers and table numbers;
  they frequently differ from the file position (cover pages, roman-numeral front matter, offset numbering).
- Every source_page you emit MUST be one of the page labels attached to the current request.
- When a register's summary row and its detailed bit table are on different attached pages, cite the page with
  the detailed bit table. When a table continues across a page break, cite the page where the register row starts.
"""

_NUMERIC_RULES = """\
NUMERIC FORMAT RULES
- Every address and value is a JSON string of the form 0x followed by UPPERCASE hexadecimal digits.
  Use a lowercase "x" and uppercase digits: "0xC3", "0x0E", "0x7FFF". Never "0XC3", "C3h", "0c3h", "195" or 195.
- Pad register addresses and 8-bit values to two digits ("0x00".."0xFF"); pad 16-bit values to four digits
  ("0x0000".."0xFFFF"); pad 32-bit values to eight digits.
- Convert datasheet notations before emitting them: "C3h" -> "0xC3", "0b0101_1010" -> "0x5A", "1010 0011b" -> "0xA3",
  decimal "90 (dec)" -> "0x5A", "$B4" -> "0xB4".
- reset_value is the documented power-on/reset value of the WHOLE register. If the datasheet gives the reset value only
  per field, assemble the register value from the field resets. If any reset bit is undefined, "x", "n/a", "-",
  "device dependent" or not documented at all, emit null. Never guess a reset value.
"""

_BIT_RULES = """\
BIT NUMBERING RULES
- Bits are numbered 0-indexed from the least significant bit: bit 0 is the LSB and bit (width_bits - 1) is the MSB.
- A field spanning bits [7:5] (also written "7..5", "b7-b5", "<7:5>" or as three adjacent cells under bit columns
  7, 6, 5) has msb = 7 and lsb = 5. A single-bit field at bit 3 has msb = 3 and lsb = 3. Always msb >= lsb.
- Bit tables drawn left-to-right as "Bit 7 ... Bit 0" are MSB first; read the column headers, never assume order.
- Fields must not overlap and must fit inside the register: 0 <= lsb <= msb <= width_bits - 1.
- For a 16-bit register drawn as two 8-bit rows (bits 15..8 then bits 7..0), number the bits across the full 16-bit
  value; a field in bits 3..1 of the upper row is msb = 11, lsb = 9.
- Reserved bits: do NOT emit fields named or described as reserved, unused, n/a, "-", RFU, or "must be written as 0/1".
  Only functional fields appear in fields[]. Gaps in the bit coverage are expected and correct.
- If a register is a single value with no sub-fields (a data output byte, a threshold word, a counter), emit
  fields: [] rather than inventing a field that repeats the register name.
- Field names are lower_snake_case ASCII identifiers matching ^[a-z][a-z0-9_]*$: "AVG_T[2:0]" -> "avg_t",
  "Data Ready" -> "data_ready", "2G_EN" -> "en_2g". Drop bit-range suffixes and punctuation from names.
- Field names must be unique inside a register. If the datasheet repeats a name, disambiguate with a suffix ("_x", "_y").
"""

_ACCESS_RULES = """\
ACCESS MODE RULES
- Map every datasheet access notation onto exactly one of "RO", "WO", "RW":
  "R", "RO", "R/O", "Read", "Read only", "Read-only", "R (status)"        -> "RO"
  "W", "WO", "W/O", "Write", "Write only", "Write-only", "W1S", "Self-clearing write strobe" -> "WO"
  "R/W", "RW", "W/R", "Read/Write", "R/W1C", "RW1C", "R/W1S", "R/C", "RC"     -> "RW"
- Register access: "RO" if every functional bit is read-only, "WO" if every functional bit is write-only, otherwise "RW".
- Field access: the access printed for that field; if none is printed use the register's access.
"""

_REGISTER_RULES = """\
REGISTER RULES
- name: UPPER_SNAKE_CASE ASCII matching ^[A-Z][A-Z0-9_]*$, taken from the datasheet's register mnemonic
  ("pwr_ctl" -> "PWR_CTL", "INT_SRC_CFG" -> "INT_SRC_CFG", "Config Register" -> "CONFIG").
  If the mnemonic starts with a digit, prefix it with "REG_". Never emit two registers with the same name.
- address: the register address/pointer/sub-address/command byte used on the bus, NOT the I2C slave address.
- One register per distinct address. Do not emit register ranges as a single entry unless the datasheet defines a
  single multi-byte register at one address.
- Multi-byte quantities split across consecutive 8-bit registers (for example DATA_H at 0x40 and DATA_L at 0x41, or
  OUT_HI / OUT_MID / OUT_LO) are emitted as SEPARATE 8-bit registers with width_bits 8, each at its own address.
- A register that is read or written as one 16-bit or 32-bit word at a single address (common for ADCs, power monitors
  and some temperature sensors) is emitted ONCE with width_bits 16 or 32, and bus.register_width_bits set to match.
  Set bus.byte_order to "big" when the most significant byte is transferred first, "little" otherwise.
- Calibration/trim/data blocks that the register map documents as a named address range (for example
  "calib00..calib25" at 0x88..0xA1) are expanded into one 8-bit register PER ADDRESS in that range, numbered
  sequentially from the first name (CALIB00 at 0x88, CALIB01 at 0x89, ... CALIB25 at 0xA1), access as documented
  (usually RO), reset_value null unless a value is given. Do this only when both range ends are explicitly listed.
- Only emit registers that are visible on the attached pages. Do not invent registers from memory of similar parts.
- description: one short plain-English sentence from the datasheet (no line breaks, at most about 120 characters).
"""

_BUS_RULES = """\
BUS RULES
- protocol: "i2c" or "spi". If the part supports both, use the protocol the caller lists as expected_protocol.
- i2c_addresses: every documented 7-bit slave address as two-digit hex strings ("0x2A", "0x2B"), never the 8-bit
  shifted read/write forms ("0x54"/"0x55"). Use [] when the protocol is "spi" or no address is visible.
- spi_read_mask: for SPI, the bit OR-ed into the address byte to request a read (commonly "0x80"); null for I2C or when
  not documented on the attached pages.
- address_bits: 8 when register addresses fit in one byte, 16 when the register pointer is two bytes.
- register_width_bits: the native width of most data/config registers (8, 16 or 32).
- byte_order: "big" or "little" as documented for multi-byte transfers; use "big" when nothing is stated.
- If the attached pages contain no bus information, still emit a best-effort bus object using expected_protocol,
  i2c_addresses [] and byte_order "big"; another request covers the bus pages.
"""

_CHIP_ID_INIT_RULES = """\
CHIP ID AND INIT SEQUENCE RULES
- chip_id_check: if a WHO_AM_I / CHIP_ID / DEVICE_ID / PART_ID / MANUFACTURER_ID register has a FIXED documented value,
  emit {register_address, expected_value, source_page}. Otherwise emit null. Never use a revision field that the
  datasheet says may change.
- init_sequence: a concrete, safe, minimal power-up sequence of 1 to 4 steps, in execution order, built only from
  values the datasheet documents (typical: verify chip id, leave sleep/standby, set a normal/continuous mode, enable
  measurement). Each step is {op, register_address, value, source_page}.
  - op "read_expect": read register_address and expect value (use for the chip id check only).
  - op "write": write value to register_address. Only write registers whose access is "RW" or "WO", and only write
    values that keep every reserved bit at its documented reset/required value.
  - Compute written values bit by bit from the field encodings; double-check the hex arithmetic.
  - Do not include soft resets, delays, calibration reads or FIFO setup. Emit [] if no safe sequence is documented.
"""

_OUTPUT_RULES = """\
OUTPUT RULES
- Output exactly ONE JSON object that validates against the JSON Schema below. No markdown fences, no comments,
  no prose before or after the object, no trailing commas.
- Every required key must be present; use null or [] where the schema allows it instead of omitting keys.
- Copy chip_id, part_number and vendor exactly as given by the caller.
- Prefer omission over fabrication: a missing register is repaired later, an invented one corrupts the driver.
"""

# --------------------------------------------------------------------------- gold worked examples

_EXAMPLE_SENSOR_INPUT = """\
Worked example A (I2C sensor with 8-bit registers). Caller metadata: chip_id "example_thermo", part_number "XT-100",
vendor "Example Semiconductor", expected_protocol "i2c", attached pages [14, 15, 16].
Visible content:
- Page 14: "Device address: 0110010b (ADR pin low) or 0110011b (ADR pin high). The register pointer auto-increments."
  Summary table: DEV_ID 00h R default 5Ah | CONTROL 01h R/W default 00h | STATUS 02h R | RESULT_HI 04h R |
  RESULT_LO 05h R.
- Page 15: CONTROL bit table: bit 7 Reserved (must be 0) | bits 6:4 AVG[2:0] averaging (100b = 16 samples) |
  bit 3 ALERT_EN alert output enable | bit 2 Reserved | bits 1:0 OP_MODE[1:0] (00 = shutdown, 01 = continuous).
  STATUS bit table: bits 7:2 unused | bit 1 ALERT_FLAG limit exceeded | bit 0 READY new result available.
- Page 16 (printed footer says "Page 12"): "Power-up: read DEV_ID and check 5Ah, then write CONTROL to start
  continuous conversion with 16-sample averaging and the alert output enabled." RESULT_HI/RESULT_LO: measurement
  result, two's complement, high byte at the lower address.
Correct output:
"""

_EXAMPLE_SENSOR_OUTPUT: dict[str, Any] = {
    "chip_id": "example_thermo",
    "part_number": "XT-100",
    "vendor": "Example Semiconductor",
    "bus": {
        "protocol": "i2c",
        "i2c_addresses": ["0x32", "0x33"],
        "spi_read_mask": None,
        "address_bits": 8,
        "register_width_bits": 8,
        "byte_order": "big",
    },
    "chip_id_check": {"register_address": "0x00", "expected_value": "0x5A", "source_page": 14},
    "registers": [
        {
            "name": "DEV_ID",
            "address": "0x00",
            "width_bits": 8,
            "access": "RO",
            "reset_value": "0x5A",
            "source_page": 14,
            "description": "Device identification register.",
            "fields": [],
        },
        {
            "name": "CONTROL",
            "address": "0x01",
            "width_bits": 8,
            "access": "RW",
            "reset_value": "0x00",
            "source_page": 15,
            "description": "Averaging, alert enable and operating mode control.",
            "fields": [
                {"name": "avg", "msb": 6, "lsb": 4, "access": "RW", "description": "Averaging selection."},
                {"name": "alert_en", "msb": 3, "lsb": 3, "access": "RW", "description": "Alert output enable."},
                {"name": "op_mode", "msb": 1, "lsb": 0, "access": "RW", "description": "Operating mode."},
            ],
        },
        {
            "name": "STATUS",
            "address": "0x02",
            "width_bits": 8,
            "access": "RO",
            "reset_value": None,
            "source_page": 15,
            "description": "Alert and result-ready flags.",
            "fields": [
                {"name": "alert_flag", "msb": 1, "lsb": 1, "access": "RO", "description": "Limit exceeded."},
                {"name": "ready", "msb": 0, "lsb": 0, "access": "RO", "description": "New result available."},
            ],
        },
        {
            "name": "RESULT_HI",
            "address": "0x04",
            "width_bits": 8,
            "access": "RO",
            "reset_value": None,
            "source_page": 16,
            "description": "Measurement result high byte, two's complement.",
            "fields": [],
        },
        {
            "name": "RESULT_LO",
            "address": "0x05",
            "width_bits": 8,
            "access": "RO",
            "reset_value": None,
            "source_page": 16,
            "description": "Measurement result low byte.",
            "fields": [],
        },
    ],
    "init_sequence": [
        {"op": "read_expect", "register_address": "0x00", "value": "0x5A", "source_page": 16},
        {"op": "write", "register_address": "0x01", "value": "0x49", "source_page": 16},
    ],
}

_EXAMPLE_SENSOR_NOTES = """\
Why: the 7-bit addresses 0110010b/0110011b become "0x32"/"0x33"; reserved bits 7 and 2 of CONTROL and the unused
STATUS bits are not emitted; CONTROL = AVG 100b (0x40) | ALERT_EN 1 (0x08) | OP_MODE 01b (0x01) = 0x49; the result
bytes are two separate 8-bit registers and the high byte comes first, so byte_order is "big"; source_page uses the
caller's label 16, not the printed footer "Page 12"; STATUS and the result registers have no documented reset value,
so reset_value is null.
"""

_EXAMPLE_ADC_INPUT = """\
Worked example B (I2C ADC with 16-bit big-endian registers). Caller metadata: chip_id "example_adc16",
part_number "XA-1600", vendor "Example Semiconductor", expected_protocol "i2c", attached pages [21, 22].
Visible content:
- Page 21: "Slave address 01011 A1 A0 (pins A1, A0 select the two low bits). The first byte after the slave address
  is the register pointer; every register is 16 bits wide and is transferred most significant byte first."
  Register map: 10h RESULT R 0000h | 11h SETUP R/W 0130h | 12h LIMIT_LO R/W 0000h | 13h LIMIT_HI R/W FFF0h.
- Page 22: SETUP bit table: bit 15 SW_RESET (W, self-clearing, write 1 to reset) | bits 14:13 Reserved |
  bits 12:10 CHANNEL[2:0] | bits 9:8 GAIN[1:0] | bit 7 CONT (1 = continuous, 0 = single-shot) | bits 6:4 RATE[2:0] |
  bits 3:0 Reserved. Reset: SW_RESET 0, CHANNEL 000b, GAIN 01b, CONT 0, RATE 011b.
Correct output:
"""

_EXAMPLE_ADC_OUTPUT: dict[str, Any] = {
    "chip_id": "example_adc16",
    "part_number": "XA-1600",
    "vendor": "Example Semiconductor",
    "bus": {
        "protocol": "i2c",
        "i2c_addresses": ["0x2C", "0x2D", "0x2E", "0x2F"],
        "spi_read_mask": None,
        "address_bits": 8,
        "register_width_bits": 16,
        "byte_order": "big",
    },
    "chip_id_check": None,
    "registers": [
        {
            "name": "RESULT",
            "address": "0x10",
            "width_bits": 16,
            "access": "RO",
            "reset_value": "0x0000",
            "source_page": 21,
            "description": "Last conversion result, two's complement.",
            "fields": [],
        },
        {
            "name": "SETUP",
            "address": "0x11",
            "width_bits": 16,
            "access": "RW",
            "reset_value": "0x0130",
            "source_page": 22,
            "description": "Reset, channel, gain, conversion mode and data rate configuration.",
            "fields": [
                {"name": "sw_reset", "msb": 15, "lsb": 15, "access": "WO", "description": "Software reset."},
                {"name": "channel", "msb": 12, "lsb": 10, "access": "RW", "description": "Input channel."},
                {"name": "gain", "msb": 9, "lsb": 8, "access": "RW", "description": "Amplifier gain."},
                {"name": "cont", "msb": 7, "lsb": 7, "access": "RW", "description": "Continuous conversion."},
                {"name": "rate", "msb": 6, "lsb": 4, "access": "RW", "description": "Data rate."},
            ],
        },
        {
            "name": "LIMIT_LO",
            "address": "0x12",
            "width_bits": 16,
            "access": "RW",
            "reset_value": "0x0000",
            "source_page": 21,
            "description": "Window comparator low limit.",
            "fields": [],
        },
        {
            "name": "LIMIT_HI",
            "address": "0x13",
            "width_bits": 16,
            "access": "RW",
            "reset_value": "0xFFF0",
            "source_page": 21,
            "description": "Window comparator high limit.",
            "fields": [],
        },
    ],
    "init_sequence": [{"op": "write", "register_address": "0x11", "value": "0x01B0", "source_page": 22}],
}

_EXAMPLE_ADC_NOTES = """\
Why: each register is one 16-bit word at a single pointer address, so width_bits is 16 and byte_order is "big"
(MSB first); 01011 A1 A0 gives 0101100b..0101111b = 0x2C..0x2F; the reserved bits 14:13 and 3:0 are not emitted;
SW_RESET is a write-only bit inside a read/write register, so the field is "WO" and the register stays "RW"; the
SETUP reset 0 00 000 01 0 011 0000b = 0x0130; there is no fixed identification register, so chip_id_check is null;
the init step sets CONT for continuous conversion (0x0130 with bit 7 set = 0x01B0) and every value has four hex digits.
"""


def _compact(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True)


# --------------------------------------------------------------------------- static prefixes


@cache
def extraction_prefix_text() -> str:
    parts = [
        "ROLE\n"
        "You are a meticulous embedded-systems engineer converting semiconductor datasheet pages into a machine-readable "
        "register map (RegisterMapIR) that is compiled directly into a no_std Rust driver and then verified by static "
        "invariants, unit tests and a simulated I2C/SPI bus. Every value you emit is executed on real hardware, so "
        "precision beats coverage. You receive one chunk of a datasheet at a time; other chunks of the same chip are "
        "extracted separately and merged deterministically by register address, so emit only what the attached pages "
        "support.\n",
        _PAGE_LABEL_RULES,
        _NUMERIC_RULES,
        _BIT_RULES,
        _ACCESS_RULES,
        _REGISTER_RULES,
        _BUS_RULES,
        _CHIP_ID_INIT_RULES,
        _OUTPUT_RULES,
        "JSON SCHEMA (RegisterMapIR)\n" + load_schema_text("RegisterMapIR"),
        "WORKED EXAMPLES\n",
        _EXAMPLE_SENSOR_INPUT + _compact(_EXAMPLE_SENSOR_OUTPUT) + "\n" + _EXAMPLE_SENSOR_NOTES,
        _EXAMPLE_ADC_INPUT + _compact(_EXAMPLE_ADC_OUTPUT) + "\n" + _EXAMPLE_ADC_NOTES,
        "END OF INSTRUCTIONS. The user message that follows contains the chip metadata and the labelled pages.\n",
    ]
    return "\n".join(parts)


@cache
def triage_prefix_text() -> str:
    parts = [
        "ROLE\n"
        "You are a fast page classifier for semiconductor datasheets. A later, more expensive stage extracts the "
        "register map ONLY from the pages you keep, so missing a register page is far worse than keeping an extra one. "
        "Classify every attached page independently.\n",
        _PAGE_LABEL_RULES,
        """\
TAGS (assign one or more per page)
- "register_map": a summary table or list of register addresses / names / reset values / access (memory map,
  register overview, command or pointer byte table).
- "bitfield_detail": a per-register bit breakdown (bit tables, bit diagrams, field descriptions with bit positions,
  field value encodings for a named register).
- "bus_protocol": I2C slave address(es), ADDR pin strapping, SPI read/write bit, register auto-increment, byte order,
  multi-byte read/write framing, pointer register usage.
- "init_sequence": power-on/startup procedure, chip/device id check, mode configuration steps, recommended register
  settings, example configuration values.
- "irrelevant": everything else: cover page, features, ordering codes, pin descriptions without bus addressing,
  absolute maximum ratings, electrical characteristics, typical performance graphs, application circuits, layout,
  package/mechanical drawings, tape and reel, revision history, legal notices, table of contents.

CLASSIFICATION RULES
- A page that contains any register address with bit or field information is relevant even if it also has prose.
- Use "irrelevant" ONLY on its own; never combine it with another tag.
- A table of contents that merely lists register names is "irrelevant".
- Timing diagrams of the bus protocol that show the slave address or read/write bit are "bus_protocol".
- When unsure whether a page is relevant, tag it with the most likely relevant tag (keep it).
- Register description pages that continue a bit table from the previous page (no heading, only bit rows) are
  "bitfield_detail".
- Pages describing interrupt, FIFO, or power-mode configuration in terms of register bits are "bitfield_detail";
  the same topics described only in prose without register names or bit positions are "irrelevant".
- Pages listing calibration/trim/compensation register addresses are "register_map".
- Pages with a "recommended settings", "quick start", "example configuration" or "programming sequence" section that
  names registers and values are "init_sequence".
- A page may carry several tags, e.g. ["register_map", "bus_protocol"] for a page with the slave address table and
  the register summary.
- reason: at most 12 words, e.g. "register summary table", "CTRL bit descriptions", "package drawing".

EXAMPLE
Attached pages [1, 2, 3, 4]: cover page with features; I2C interface section with the slave address table;
register overview table; package outline drawing. Correct output:
{"pages":[{"page_number":1,"tags":["irrelevant"],"reason":"cover and features"},{"page_number":2,"tags":["bus_protocol"],"reason":"I2C slave address table"},{"page_number":3,"tags":["register_map"],"reason":"register overview table"},{"page_number":4,"tags":["irrelevant"],"reason":"package drawing"}]}

OUTPUT RULES
- Output exactly ONE JSON object validating against the JSON Schema below; no markdown fences or prose.
- Return exactly one entry per attached page, using the caller's page labels as page_number, in ascending order.
- Do not return entries for pages that were not attached.
""",
        "JSON SCHEMA (TriageWindowResult)\n" + load_schema_text("TriageWindowResult"),
        "END OF INSTRUCTIONS. The user message that follows contains the chip metadata and the labelled pages.\n",
    ]
    return "\n".join(parts)


@cache
def repair_prefix_text() -> str:
    parts = [
        "ROLE\n"
        "You are a senior embedded-systems engineer repairing a machine-extracted register map (RegisterMapIR) that "
        "failed automated verification (static invariants, Rust compilation/unit tests, or a simulated I2C/SPI bus). "
        "You receive the exact verification failures, the JSON of ONLY the affected registers plus bus, chip_id_check "
        "and init_sequence, and high-resolution images of the cited datasheet pages. Re-read the pages and return a "
        "minimal patch that makes the register map correct according to the datasheet.\n",
        """\
REPAIR RULES
- Fix the root cause shown on the pages; do not silence a failure by deleting a correct register or field.
- diagnosis: one or two sentences naming what was wrong and which page proves the fix.
- upsert_registers: complete replacement objects (all keys) for every register you change or add. A register is
  matched by address; to rename one, upsert it at its address with the new name.
- delete_register_addresses: addresses of phantom or duplicate registers that do not exist on the pages; else [].
- updated_bus / updated_chip_id_check / updated_init_sequence: null to keep the current value unchanged; otherwise
  the complete corrected object (or list). Note: for updated_chip_id_check, null means "keep unchanged".
- Typical failures: overlapping fields (re-read the bit columns), msb/lsb outside width_bits (wrong width or wrong
  bit numbering), reset_value wider than the register, init_sequence writing an RO or unknown register, duplicate
  names or addresses, invalid I2C address (use the 7-bit form), wrong byte order for 16-bit registers.
""",
        _PAGE_LABEL_RULES,
        _NUMERIC_RULES,
        _BIT_RULES,
        _ACCESS_RULES,
        """\
OUTPUT RULES
- Output exactly ONE JSON object validating against the RepairPatch JSON Schema below; no markdown fences or prose.
""",
        "JSON SCHEMA (RepairPatch)\n" + load_schema_text("RepairPatch"),
        "END OF INSTRUCTIONS. The user message that follows contains the failures, the IR slice and the pages.\n",
    ]
    return "\n".join(parts)


@cache
def build_extraction_prefix() -> dict[str, Any]:
    return developer_message(extraction_prefix_text())


@cache
def build_triage_prefix() -> dict[str, Any]:
    return developer_message(triage_prefix_text())


@cache
def build_repair_prefix() -> dict[str, Any]:
    return developer_message(repair_prefix_text())


@cache
def prefix_fingerprints() -> dict[str, str]:
    """SHA-256 of each static prefix, keyed by stage name ("triage", "extract", "repair")."""
    return {
        "triage": prefix_fingerprint(triage_prefix_text()),
        "extract": prefix_fingerprint(extraction_prefix_text()),
        "repair": prefix_fingerprint(repair_prefix_text()),
    }


def __getattr__(name: str) -> Any:
    # `prompts.PREFIX_SHA256` -> {"triage": ..., "extract": ..., "repair": ...}, computed lazily on first access.
    if name == "PREFIX_SHA256":
        return dict(prefix_fingerprints())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# --------------------------------------------------------------------------- dynamic user messages


def _page_list(pages: Sequence[int]) -> str:
    return "[" + ", ".join(str(int(p)) for p in pages) + "]"


def build_triage_user_message(
    *,
    chip_id: str,
    part_number: str,
    vendor: str,
    pages: Sequence[int],
    media_blocks: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    text = (
        f"chip_id: {chip_id}\n"
        f"part_number: {part_number}\n"
        f"vendor: {vendor}\n"
        f"attached_pages (1-indexed file positions): {_page_list(pages)}\n"
        f"Classify each of these {len(pages)} page(s) and return exactly one entry per attached page."
    )
    return user_message(text, media_blocks)


def build_extraction_user_message(
    *,
    chip_id: str,
    part_number: str,
    vendor: str,
    expected_protocol: str,
    pages: Sequence[int],
    media_blocks: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    text = (
        f"chip_id: {chip_id}\n"
        f"part_number: {part_number}\n"
        f"vendor: {vendor}\n"
        f"expected_protocol: {expected_protocol}\n"
        f"attached_pages (1-indexed file positions): {_page_list(pages)}\n"
        "Extract the RegisterMapIR for the registers visible on these pages. Every source_page must be one of the "
        "attached page labels."
    )
    return user_message(text, media_blocks)


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, Mapping):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_jsonable(v) for v in obj]
    return obj


def build_repair_user_message(
    *,
    failures: Sequence[Any],
    ir_slice_json: str | Mapping[str, Any],
    pages: Sequence[int],
    media_blocks: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    slice_text = ir_slice_json if isinstance(ir_slice_json, str) else json.dumps(_jsonable(ir_slice_json), indent=1)
    text = (
        "verification_failures:\n"
        f"{json.dumps(_jsonable(list(failures)), indent=1)}\n"
        "current_ir_slice:\n"
        f"{slice_text}\n"
        f"attached_pages (1-indexed file positions): {_page_list(pages)}\n"
        "Return a RepairPatch that fixes these failures according to the attached pages."
    )
    return user_message(text, media_blocks)
