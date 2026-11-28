from __future__ import annotations

import json
import re

import pytest

from spec2driver import prompts
from spec2driver.models import RegisterMapIR, VerificationFailure, load_schema_text

PREFIX_BUILDERS = {
    "triage": (prompts.build_triage_prefix, prompts.triage_prefix_text),
    "extract": (prompts.build_extraction_prefix, prompts.extraction_prefix_text),
    "repair": (prompts.build_repair_prefix, prompts.repair_prefix_text),
}

# Bit ranges such as "14:12" are legitimate, so only full clock times (HH:MM:SS / HH:MM am|pm|utc) count.
DATE_OR_TIME = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}:\d{2}\b|\b\d{1,2}:\d{2}\s?(am|pm|utc|gmt)\b"
    r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b|\b(19|20)\d{6}\b|\b1[67]\d{8}\b"
)


@pytest.fixture
def manifest_chips(repo_root):
    return json.loads((repo_root / "datasheets" / "manifest.template.json").read_text())["chips"]


@pytest.mark.parametrize("name", sorted(PREFIX_BUILDERS))
def test_prefix_is_cached_and_byte_identical(name):
    build, text_fn = PREFIX_BUILDERS[name]
    a, b = build(), build()
    assert a is b
    assert json.dumps(a) == json.dumps(b)
    assert a["role"] == "developer"
    assert a["content"] == [{"type": "input_text", "text": text_fn()}]
    assert prompts.prefix_fingerprint(text_fn()) == prompts.prefix_fingerprints()[name]
    assert prompts.PREFIX_SHA256[name] == prompts.prefix_fingerprints()[name]


@pytest.mark.parametrize("name", sorted(PREFIX_BUILDERS))
def test_prefix_has_no_chip_names_or_timestamps(name, manifest_chips):
    text = PREFIX_BUILDERS[name][1]().lower()
    for chip in manifest_chips:
        assert chip["chip_id"].lower() not in text, chip["chip_id"]
        assert chip["part_number"].lower() not in text, chip["part_number"]
    assert not DATE_OR_TIME.search(text), DATE_OR_TIME.search(text)


def test_prefix_identical_across_chips_user_messages_differ():
    m1 = prompts.build_extraction_user_message(
        chip_id="chip_a", part_number="A1", vendor="V", expected_protocol="i2c", pages=[3, 4], media_blocks=[]
    )
    p1 = prompts.build_extraction_prefix()
    m2 = prompts.build_extraction_user_message(
        chip_id="chip_b", part_number="B2", vendor="W", expected_protocol="spi", pages=[9], media_blocks=[]
    )
    p2 = prompts.build_extraction_prefix()
    assert p1 is p2
    assert m1 != m2
    assert "chip_a" not in prompts.extraction_prefix_text()


def test_prefix_token_sizes():
    est = prompts.estimate_tokens
    assert 3_500 <= est(prompts.extraction_prefix_text()) <= 6_000
    assert 1_024 <= est(prompts.triage_prefix_text()) <= 3_000
    assert 1_500 <= est(prompts.repair_prefix_text()) <= 6_000


def test_schema_text_embedded_verbatim():
    assert load_schema_text("RegisterMapIR") in prompts.extraction_prefix_text()
    assert load_schema_text("TriageWindowResult") in prompts.triage_prefix_text()
    assert load_schema_text("RepairPatch") in prompts.repair_prefix_text()


def test_extraction_prefix_covers_rules():
    text = prompts.extraction_prefix_text()
    for needle in ['"RO"', '"WO"', '"RW"', "reserved", "msb", "lsb", "source_page", "Page N:", "chip_id_check",
                   "init_sequence", "width_bits 16", "byte_order", "0xC3"]:
        assert needle in text, needle


@pytest.mark.parametrize("example", [prompts._EXAMPLE_SENSOR_OUTPUT, prompts._EXAMPLE_ADC_OUTPUT])
def test_gold_examples_are_valid_and_consistent(example):
    ir = RegisterMapIR.model_validate(example)
    assert json.dumps(example, separators=(",", ":")) in prompts.extraction_prefix_text()
    for reg in ir.registers:
        used = 0
        for f in reg.fields:
            assert 0 <= f.lsb <= f.msb < reg.width_bits
            mask = ((1 << (f.msb - f.lsb + 1)) - 1) << f.lsb
            assert used & mask == 0
            used |= mask
        if reg.reset_value is not None:
            assert int(reg.reset_value, 16) < (1 << reg.width_bits)
            assert len(reg.reset_value) - 2 == reg.width_bits // 4
    by_addr = {r.address_int: r for r in ir.registers}
    for step in ir.init_sequence:
        reg = by_addr[int(step.register_address, 16)]
        if step.op == "write":
            assert reg.access in ("RW", "WO")


def test_user_messages_place_metadata_then_media():
    media = [{"type": "input_text", "text": "Page 5:"}, {"type": "input_image", "image_url": "data:image/png;base64,AA"}]
    triage = prompts.build_triage_user_message(
        chip_id="chip_a", part_number="A1", vendor="V", pages=[5], media_blocks=media
    )
    assert triage["role"] == "user"
    assert triage["content"][0]["type"] == "input_text"
    assert "chip_a" in triage["content"][0]["text"]
    assert "[5]" in triage["content"][0]["text"]
    assert triage["content"][1:] == media
    ext = prompts.build_extraction_user_message(
        chip_id="chip_a", part_number="A1", vendor="V", expected_protocol="i2c", pages=[5], media_blocks=media
    )
    assert "expected_protocol: i2c" in ext["content"][0]["text"]
    assert ext["content"][1:] == media


def test_repair_user_message_serializes_failures():
    failure = VerificationFailure(gate="gate1a", register_name="CTRL", source_page=4, error_text="bits overlap")
    msg = prompts.build_repair_user_message(
        failures=[failure], ir_slice_json={"registers": []}, pages=[3, 4, 5], media_blocks=[]
    )
    text = msg["content"][0]["text"]
    assert "bits overlap" in text
    assert '"registers": []' in text
    assert "[3, 4, 5]" in text
    msg2 = prompts.build_repair_user_message(failures=[], ir_slice_json='{"x": 1}', pages=[1], media_blocks=[])
    assert '{"x": 1}' in msg2["content"][0]["text"]
