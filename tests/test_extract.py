from __future__ import annotations

import json

import pytest

from fakes import FakeEmberClient, datasheet_texts, make_pdf
from spec2driver import extract, prompts
from spec2driver.ember_client import ContextBudgetError
from spec2driver.models import RegisterMapIR, TriagePage, TriageResult, load_schema

BUS = {
    "protocol": "i2c",
    "i2c_addresses": ["0x77", "0x76"],
    "spi_read_mask": None,
    "address_bits": 8,
    "register_width_bits": 8,
    "byte_order": "big",
}


def reg(name, address, page, *, fields=(), access="RW", width=8, reset=None, desc="d"):
    return {
        "name": name,
        "address": address,
        "width_bits": width,
        "access": access,
        "reset_value": reset,
        "source_page": page,
        "description": desc,
        "fields": [dict(f) for f in fields],
    }


def field(name, msb, lsb, access="RW"):
    return {"name": name, "msb": msb, "lsb": lsb, "access": access, "description": name}


def chunk_ir(registers, *, bus=None, chip_id_check=None, init=()):
    return {
        "chip_id": "wrong_id_from_model",
        "part_number": "X",
        "vendor": "Y",
        "bus": bus,
        "chip_id_check": chip_id_check,
        "registers": list(registers),
        "init_sequence": list(init),
    }


def make_triage(kept, bus_pages=(), page_count=40, chip_id="demo_chip"):
    pages = [
        TriagePage(
            page_number=p,
            tags=["bus_protocol"] if p in bus_pages else (["register_map"] if p in kept else ["irrelevant"]),
            reason="t",
        )
        for p in range(1, page_count + 1)
    ]
    return TriageResult(chip_id=chip_id, page_count=page_count, pages=pages, kept_pages=sorted(kept))


def merge(chunks, **kw):
    return extract.merge_chunk_irs("demo_chip", "DEMO-1", "Example", chunks, **kw)


# --------------------------------------------------------------------------- chunk planning


def test_plan_chunks_bus_pages_first_and_every_page_once():
    kept = [2, 3, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15, 20, 21]
    tri = make_triage(kept, bus_pages=[3, 10, 11, 12])
    plan = extract.plan_chunks(tri, chunk_size=8)
    first_pages, first_bus = plan[0]
    assert first_bus is True
    assert {3, 10, 11} <= set(first_pages)
    assert len(first_pages) == 8
    flat = [p for pages, _ in plan for p in pages]
    assert sorted(flat) == kept and len(flat) == len(set(flat))
    assert all(len(pages) <= 8 for pages, _ in plan)
    assert [has_bus for _, has_bus in plan] == [True, True]  # page 12 (4th bus page) lands in chunk 2


def test_plan_chunks_without_bus_pages_and_fallback_pages():
    # fallback-kept pages are tagged irrelevant; they must still be chunked.
    tri = TriageResult(
        chip_id="demo_chip",
        page_count=20,
        pages=[TriagePage(page_number=p, tags=["irrelevant"], reason="not returned") for p in range(1, 21)],
        kept_pages=list(range(1, 11)),
        fallback_used=True,
    )
    plan = extract.plan_chunks(tri, chunk_size=8)
    assert plan == [(list(range(1, 9)), False), ([9, 10], False)]


# --------------------------------------------------------------------------- normaliser


def test_normalizer_salvages_and_drops():
    raw = {
        "chip_id": "WRONG",
        "bus": {"protocol": "I2C", "i2c_addresses": ["0x76", "77h", "0x76", "bogus"], "spi_read_mask": None,
                "address_bits": "8", "register_width_bits": 8, "byte_order": "MSB first"},
        "chip_id_check": {"register_address": "0xd0", "expected_value": "60h", "source_page": 5},
        "registers": [
            {"name": "ctrl meas", "address": "0xf4", "width_bits": 8, "access": "R/W", "reset_value": "0x0",
             "source_page": 6, "description": "  Control\n measurement ",
             "fields": [
                 {"name": "OSRS_T[2:0]", "msb": 5, "lsb": 7, "access": "R/W", "description": "t"},
                 {"name": "Reserved", "msb": 4, "lsb": 2, "access": "R", "description": ""},
                 {"name": "type", "msb": 1, "lsb": 1, "description": "no access -> inherit"},
                 {"name": "type", "msb": 0, "lsb": 0, "access": "R", "description": "dup name"},
                 {"name": "too_wide", "msb": 40, "lsb": 0, "access": "RW", "description": "bad"},
             ]},
            {"name": "1st reg", "address": "D0h", "access": "Read Only", "reset_value": "N/A", "source_page": 99,
             "description": "id", "fields": []},
            {"name": "noaddr", "address": "??", "access": "RW", "source_page": 5, "description": "", "fields": []},
            {"name": "noaccess", "address": "0x10", "source_page": 5, "description": "", "fields": []},
            {"name": "TempOut", "address": 0x22, "width_bits": "16-bit", "access": "RO", "reset_value": "0x0",
             "source_page": 5, "description": "", "fields": []},
        ],
        "init_sequence": [
            {"op": "Write", "register_address": "0xf4", "value": "0x27", "source_page": 6},
            {"op": "delay", "register_address": "0xf4", "value": "0x27", "source_page": 6},
        ],
    }
    out = extract.normalize_chunk_ir(raw, chip_id="demo_chip", part_number="DEMO-1", vendor="Ex", pages=[5, 6])
    assert out["chip_id"] == "demo_chip"
    assert out["bus"]["i2c_addresses"] == ["0x76", "0x77"]
    assert out["bus"]["byte_order"] == "big"
    assert out["chip_id_check"] == {"register_address": "0xD0", "expected_value": "0x60", "source_page": 5}
    regs = {r["address"]: r for r in out["registers"]}
    assert set(regs) == {"0xF4", "0xD0", "0x22"}
    ctrl = regs["0xF4"]
    assert ctrl["name"] == "CTRL_MEAS"
    assert ctrl["access"] == "RW"
    assert ctrl["reset_value"] == "0x00"
    assert ctrl["description"] == "Control measurement"
    assert [(f["name"], f["msb"], f["lsb"], f["access"]) for f in ctrl["fields"]] == [
        ("osrs_t", 7, 5, "RW"),
        ("type_", 1, 1, "RW"),
        ("type_2", 0, 0, "RO"),
    ]
    ident = regs["0xD0"]
    assert ident["name"] == "REG_1ST_REG"
    assert ident["access"] == "RO"
    assert ident["reset_value"] is None
    assert ident["source_page"] == 6  # 99 not attached -> nearest attached page
    temp = regs["0x22"]
    assert temp["name"] == "TEMP_OUT" and temp["width_bits"] == 16 and temp["reset_value"] == "0x0000"
    assert out["init_sequence"] == [{"op": "write", "register_address": "0xF4", "value": "0x27", "source_page": 6}]
    # idempotent
    again = extract.normalize_chunk_ir(out, chip_id="demo_chip", part_number="DEMO-1", vendor="Ex", pages=[5, 6])
    assert again == out


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0xd0", 0xD0), ("D0h", 0xD0), ("$F4", 0xF4), ("0b0110_0000", 0x60), ("1010 0011b", 0xA3), (208, 208),
     ("208", None), ("n/a", None), (None, None), (True, None), (-1, None)],
)
def test_parse_hex_int(raw, expected):
    assert extract.parse_hex_int(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("R", "RO"), ("R/O", "RO"), ("read-only", "RO"), ("W", "WO"), ("W/O", "WO"), ("Write Only", "WO"),
     ("R/W", "RW"), ("RW", "RW"), ("R/W1C", "RW"), ("rw1c", "RW"), ("??", None), (None, None)],
)
def test_normalize_access(raw, expected):
    assert extract.normalize_access(raw) == expected


def test_name_sanitizers():
    assert extract.sanitize_register_name("int-pin cfg") == "INT_PIN_CFG"
    assert extract.sanitize_register_name("IntPinCfg") == "INT_PIN_CFG"
    assert extract.sanitize_register_name("2nd") == "REG_2ND"
    assert extract.sanitize_register_name("", 0xF4) == "REG_F4"
    assert extract.sanitize_field_name("match") == "match_"
    assert extract.sanitize_field_name("mode") == "mode"
    assert extract.sanitize_field_name("2G_EN") == "r_2g_en"
    assert extract.sanitize_field_name("_x[3]") == "x"
    assert extract.is_reserved_field_name("RSVD_3")
    assert not extract.is_reserved_field_name("resolution")


# --------------------------------------------------------------------------- merger


def test_merge_summary_vs_detail_richer_wins_and_conflicts_recorded():
    summary = chunk_ir(
        [reg("CTRL_MEAS", "0xF4", 5, reset="0x00", width=8, access="RO"), reg("ID", "0xD0", 5, access="RO")],
        bus=BUS,
    )
    detail = chunk_ir(
        [reg("ctrl_meas", "0xf4", 9, fields=[field("osrs_t", 7, 5), field("mode", 1, 0)], width=16, desc="detail")]
    )
    ir, conflicts = merge([([5], True, summary), ([9], False, detail)])
    ctrl = ir.register_by_address(0xF4)
    assert ctrl.source_page == 9
    assert [f.name for f in ctrl.fields] == ["osrs_t", "mode"]
    assert ctrl.width_bits == 16 and ctrl.access == "RW"
    kinds = sorted(c["kind"] for c in conflicts)
    assert kinds == ["access", "width_bits"]
    width = next(c for c in conflicts if c["kind"] == "width_bits")
    assert width == {
        "kind": "width_bits", "address": "0xF4", "kept": 16, "discarded": 8, "kept_name": "CTRL_MEAS",
        "discarded_name": "CTRL_MEAS", "kept_source_page": 9, "discarded_source_page": 5,
    }
    assert ctrl.reset_value is None  # widths differ -> summary reset not adopted


def test_merge_fills_reset_from_summary_when_same_width():
    summary = chunk_ir([reg("CONFIG", "0xF5", 5, reset="0x00")], bus=BUS)
    detail = chunk_ir([reg("CONFIG", "0xF5", 9, fields=[field("t_sb", 7, 5)])])
    ir, conflicts = merge([([5], True, summary), ([9], False, detail)])
    assert ir.registers[0].reset_value == "0x00"
    assert ir.registers[0].source_page == 9
    assert conflicts == []


def test_merge_sorts_dedupes_names_and_escapes_keywords():
    c1 = chunk_ir([reg("STATUS", "0xF3", 5), reg("DATA", "0x10", 5, fields=[field("type", 7, 0)])], bus=BUS)
    c2 = chunk_ir([reg("STATUS", "0x20", 9)])
    ir, conflicts = merge([([5], True, c1), ([9], False, c2)])
    assert [r.address for r in ir.registers] == ["0x10", "0x20", "0xF3"]
    assert [r.name for r in ir.registers] == ["DATA", "STATUS", "STATUS_2"]
    assert ir.registers[0].fields[0].name == "type_"
    assert conflicts == [{"kind": "duplicate_name", "address": "0xF3", "original": "STATUS", "renamed": "STATUS_2"}]


def test_merge_bus_chip_id_and_init():
    other_bus = dict(BUS, i2c_addresses=["0x76", "0x10"], byte_order="little")
    step_id = {"op": "read_expect", "register_address": "0xD0", "value": "0x60", "source_page": 5}
    step_w = {"op": "write", "register_address": "0xF4", "value": "0x27", "source_page": 9}
    c1 = chunk_ir([reg("A", "0xF4", 9)], bus=other_bus, init=[step_w])  # no bus pages in this chunk
    c2 = chunk_ir([reg("ID", "0xD0", 5, access="RO")], bus=BUS, init=[step_id, step_w],
                  chip_id_check={"register_address": "0xD0", "expected_value": "0x60", "source_page": 5})
    c3 = chunk_ir([], chip_id_check={"register_address": "0xD0", "expected_value": "0x61", "source_page": 12})
    ir, _ = merge([([9], False, c1), ([5], True, c2), ([12], False, c3)])
    assert ir.chip_id == "demo_chip" and ir.part_number == "DEMO-1" and ir.vendor == "Example"
    assert ir.bus.byte_order == "big"  # preferred: the chunk with bus_protocol pages
    assert ir.bus.i2c_addresses == ["0x10", "0x76", "0x77"]
    assert ir.chip_id_check.expected_value == "0x60"
    assert [(s.op, s.register_address, s.value) for s in ir.init_sequence] == [
        ("write", "0xF4", "0x27"),
        ("read_expect", "0xD0", "0x60"),
    ]


def test_merge_pads_init_values_to_register_width():
    regs = [reg("CONFIG", "0x01", 3, width=16, reset="0x583")]
    init = [{"op": "write", "register_address": "0x01", "value": "0x83", "source_page": 3}]
    ir, _ = merge([([3], True, chunk_ir(regs, bus=dict(BUS, register_width_bits=16), init=init))])
    assert ir.registers[0].reset_value == "0x0583"
    assert ir.init_sequence[0].value == "0x0083"


def test_merge_without_bus_synthesizes_default_and_records_conflict():
    ir, conflicts = merge([([3], False, chunk_ir([reg("A", "0x00", 3)]))], expected_protocol="spi")
    assert ir.bus.protocol == "spi" and ir.bus.spi_read_mask == "0x80"
    assert conflicts[0]["kind"] == "bus_missing"


def test_merge_empty_raises():
    with pytest.raises(extract.ExtractionError):
        merge([([3], True, chunk_ir([], bus=BUS)), ([4], False, {"garbage": True})])


# --------------------------------------------------------------------------- Stage 2 driver


PAGE_REGS = {
    5: [reg("ID", "0xD0", 5, access="RO", reset="0x60"), reg("CTRL_MEAS", "0xF4", 5, reset="0x00")],
    6: [reg("CTRL_MEAS", "0xF4", 6, fields=[field("osrs_t", 7, 5), field("mode", 1, 0)])],
    7: [],
    8: [reg("CONFIG", "0xF5", 8, fields=[field("t_sb", 7, 5)])],
    9: [reg("STATUS", "0xF3", 9, access="RO", fields=[field("measuring", 3, 3, "RO")])],
    10: [reg("RESET", "0xE0", 10, access="WO")],
}


def responder(call):
    pages = call["pages"]
    regs = [r for p in pages for r in PAGE_REGS.get(p, [])]
    bus = BUS if 7 in pages else None
    cic = {"register_address": "0xD0", "expected_value": "0x60", "source_page": 5} if 5 in pages else None
    init = [{"op": "write", "register_address": "0xF4", "value": "0x27", "source_page": 6}] if 6 in pages else []
    return chunk_ir(regs, bus=bus, chip_id_check=cic, init=init)


@pytest.fixture
def pdf(tmp_path):
    return make_pdf(tmp_path / "sheet.pdf", datasheet_texts(12))


TRIAGE = make_triage([5, 6, 7, 8, 9, 10], bus_pages=[7], page_count=12)


async def run(client, pdf, tmp_path, **kw):
    kw.setdefault("mode", "png")
    kw.setdefault("triage", TRIAGE)
    return await extract.extract_chip(
        client, chip_id="demo_chip", part_number="DEMO-1", vendor="Example", expected_protocol="i2c",
        pdf_path=pdf, work_dir=tmp_path / "work", **kw
    )


def assert_prefix_first(calls):
    prefix = prompts.build_extraction_prefix()
    for call in calls:
        assert call["input"][0] is prefix
        assert call["input"][0]["content"][0]["text"] == prompts.extraction_prefix_text()


async def test_extract_end_to_end(pdf, tmp_path):
    client = FakeEmberClient(responder)
    ir = await run(client, pdf, tmp_path, chunk_size=3)
    assert sorted(c["pages"] for c in client.calls) == [[5, 6, 7], [8, 9, 10]]
    schema = load_schema("RegisterMapIR")
    for call in client.calls:
        assert call["effort"] == "low"
        assert call["stage"] == "extract"
        assert call["max_output_tokens"] == 16384
        assert call["json_schema"] == schema
        assert call["schema_name"] == "RegisterMapIR"
        text = call["input"][1]["content"][0]["text"]
        assert "chip_id: demo_chip" in text and "expected_protocol: i2c" in text
    assert_prefix_first(client.calls)
    assert [r.address for r in ir.registers] == ["0xD0", "0xE0", "0xF3", "0xF4", "0xF5"]
    ctrl = ir.register_by_address("0xF4")
    assert ctrl.source_page == 6 and ctrl.reset_value == "0x00" and len(ctrl.fields) == 2
    assert ir.bus.i2c_addresses == ["0x76", "0x77"]
    assert ir.chip_id_check.register_address == "0xD0"
    chip_dir = tmp_path / "work" / "demo_chip"
    assert RegisterMapIR.model_validate_json((chip_dir / "ir_raw.json").read_text()) == ir
    assert json.loads((chip_dir / "merge_conflicts.json").read_text()) == []


async def test_png_dpi_150_and_pdf_mode(pdf, tmp_path):
    import base64

    import pymupdf

    client = FakeEmberClient(responder)
    await run(client, pdf, tmp_path)
    block = next(b for b in client.calls[0]["input"][1]["content"] if b["type"] == "input_image")
    assert pymupdf.Pixmap(base64.b64decode(block["image_url"].split(",", 1)[1])).width == round(612 * 150 / 72)
    pdf_client = FakeEmberClient(responder)
    await run(pdf_client, pdf, tmp_path, mode="pdf", force=True)
    assert len(pdf_client.calls) == 1
    assert [b["type"] for b in pdf_client.calls[0]["input"][1]["content"]] == ["input_text", "input_text", "input_file"]


async def test_context_budget_halving_8_4_2_1(pdf, tmp_path):
    triage = make_triage([3, 4, 5, 6, 7, 8, 9, 10], bus_pages=[7], page_count=12)
    client = FakeEmberClient(responder, tokens_per_page=100_000)
    ir = await run(client, pdf, tmp_path, triage=triage)
    assert sorted(len(c["pages"]) for c in client.rejected) == [2, 2, 2, 2, 4, 4, 8]
    assert sorted(c["pages"] for c in client.calls) == [[p] for p in range(3, 11)]
    assert ir.bus.i2c_addresses == ["0x76", "0x77"]
    assert_prefix_first(client.calls)


async def test_single_page_too_big_raises(pdf, tmp_path):
    client = FakeEmberClient(responder, tokens_per_page=300_000)
    with pytest.raises(ContextBudgetError):
        await run(client, pdf, tmp_path)
    assert not (tmp_path / "work" / "demo_chip" / "ir_raw.json").exists()


async def test_checkpoint_idempotency_and_force(pdf, tmp_path):
    first = await run(FakeEmberClient(responder), pdf, tmp_path)
    again = FakeEmberClient(responder)
    assert await run(again, pdf, tmp_path) == first
    assert again.calls == [] and again.rejected == []
    forced = FakeEmberClient(responder)
    assert await run(forced, pdf, tmp_path, force=True) == first
    assert len(forced.calls) == 1


async def test_partial_failure_resumes_without_repaying_completed_chunks(pdf, tmp_path):
    def flaky(call):
        if 8 in call["pages"]:
            return RuntimeError("HTTP 500 after retries")
        return responder(call)

    client = FakeEmberClient(flaky)
    with pytest.raises(RuntimeError):
        await run(client, pdf, tmp_path, chunk_size=3)
    assert len(client.calls) == 2  # sibling chunk was allowed to finish
    assert not (tmp_path / "work" / "demo_chip" / "ir_raw.json").exists()
    retry = FakeEmberClient(responder)
    ir = await run(retry, pdf, tmp_path, chunk_size=3)
    assert [c["pages"] for c in retry.calls] == [[8, 9, 10]]
    assert len(ir.registers) == 5


async def test_no_registers_raises_and_writes_no_checkpoint(pdf, tmp_path):
    client = FakeEmberClient(lambda call: "not json at all")
    with pytest.raises(extract.ExtractionError):
        await run(client, pdf, tmp_path)
    assert not (tmp_path / "work" / "demo_chip" / "ir_raw.json").exists()


async def test_triage_with_no_kept_pages_raises(pdf, tmp_path):
    client = FakeEmberClient(responder)
    with pytest.raises(extract.ExtractionError):
        await run(client, pdf, tmp_path, triage=make_triage([], page_count=12))
    assert client.calls == []
