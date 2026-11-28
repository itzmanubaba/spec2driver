from __future__ import annotations

import asyncio
import base64

import pymupdf
import pytest

from fakes import FakeEmberClient, datasheet_texts, make_pdf
from spec2driver import prompts, triage
from spec2driver.ember_client import ContextBudgetError
from spec2driver.models import TriageResult, load_schema

TRUTH = {5: ["register_map"], 6: ["bitfield_detail"], 7: ["bus_protocol"]}


def truthful(call):
    return {
        "pages": [
            {"page_number": p, "tags": TRUTH.get(p, ["irrelevant"]), "reason": "synthetic"} for p in call["pages"]
        ]
    }


@pytest.fixture
def pdf(tmp_path):
    return make_pdf(tmp_path / "sheet.pdf", datasheet_texts(30))


async def run(client, pdf, tmp_path, **kw):
    kw.setdefault("mode", "png")
    return await triage.triage_chip(
        client, chip_id="demo_chip", part_number="DEMO-1", vendor="Example", pdf_path=pdf,
        work_dir=tmp_path / "work", **kw
    )


def assert_prefix_first(calls):
    prefix = prompts.build_triage_prefix()
    for call in calls:
        assert call["input"][0] is prefix
        assert call["input"][0]["content"][0]["text"] == prompts.triage_prefix_text()
        assert call["input"][1]["role"] == "user"


async def test_windows_params_and_keep_rule(pdf, tmp_path):
    client = FakeEmberClient(truthful)
    result = await run(client, pdf, tmp_path)
    assert sorted(c["pages"] for c in client.calls) == [list(range(1, 13)), list(range(13, 25)), list(range(25, 31))]
    schema = load_schema("TriageWindowResult")
    for call in client.calls:
        assert call["effort"] == "minimal"
        assert call["stage"] == "triage"
        assert call["max_output_tokens"] == 4096
        assert call["json_schema"] == schema
        assert call["schema_name"] == "TriageWindowResult"
        assert call["ingest_mode"] == "png"
        assert call["chip_id"] == "demo_chip"
        images = [b for b in call["input"][1]["content"] if b["type"] == "input_image"]
        assert len(images) == len(call["pages"])
    assert_prefix_first(client.calls)
    assert result.kept_pages == [5, 6, 7]
    assert result.fallback_used is False
    assert [p.page_number for p in result.pages] == list(range(1, 31))
    saved = TriageResult.model_validate_json((tmp_path / "work" / "demo_chip" / "triage.json").read_text())
    assert saved == result


async def test_png_mode_renders_at_100_dpi(pdf, tmp_path):
    client = FakeEmberClient(truthful)
    await run(client, pdf, tmp_path)
    block = next(b for b in client.calls[0]["input"][1]["content"] if b["type"] == "input_image")
    png = base64.b64decode(block["image_url"].split(",", 1)[1])
    pix = pymupdf.Pixmap(png)
    assert pix.width == round(612 * 100 / 72)
    assert pix.n == 1


async def test_pdf_mode_sends_one_slice_per_window(pdf, tmp_path):
    client = FakeEmberClient(truthful)
    result = await run(client, pdf, tmp_path, mode="pdf")
    for call in client.calls:
        files = [b for b in call["input"][1]["content"] if b["type"] == "input_file"]
        assert len(files) == 1
        assert call["ingest_mode"] == "pdf"
    assert result.kept_pages == [5, 6, 7]


async def test_context_budget_error_halves_window(pdf, tmp_path):
    # 12 pages * 20k = 240k > 195k -> split to 6-page windows (120k).
    client = FakeEmberClient(truthful, tokens_per_page=20_000)
    result = await run(client, pdf, tmp_path)
    assert sorted(c["pages"] for c in client.rejected) == [list(range(1, 13)), list(range(13, 25))]
    assert sorted(c["pages"] for c in client.calls) == [
        list(range(1, 7)), list(range(7, 13)), list(range(13, 19)), list(range(19, 25)), list(range(25, 31))
    ]
    assert result.kept_pages == [5, 6, 7]
    assert_prefix_first(client.calls)


async def test_halving_with_semaphore_of_one_does_not_deadlock(pdf, tmp_path):
    client = FakeEmberClient(truthful, tokens_per_page=40_000)
    result = await asyncio.wait_for(run(client, pdf, tmp_path, semaphore=asyncio.Semaphore(1)), timeout=20)
    assert result.kept_pages == [5, 6, 7]
    assert client.max_in_flight == 1
    assert max(len(c["pages"]) for c in client.calls) <= 4


async def test_single_page_still_too_big_raises(pdf, tmp_path):
    client = FakeEmberClient(truthful, tokens_per_page=200_000)
    with pytest.raises(ContextBudgetError):
        await run(client, pdf, tmp_path, window_size=2)
    assert not (tmp_path / "work" / "demo_chip" / "triage.json").exists()


async def test_fallback_to_hex_pages(pdf, tmp_path):
    client = FakeEmberClient(lambda call: {"pages": []})
    result = await run(client, pdf, tmp_path)
    assert result.fallback_used is True
    assert result.kept_pages == [5, 6, 7]
    assert all(p.reason == triage.NOT_RETURNED_REASON for p in result.pages)


async def test_messy_response_is_salvaged(pdf, tmp_path):
    def messy(call):
        pages = call["pages"]
        entries = [
            {"page_number": 99, "tags": ["register_map"], "reason": "outside window"},
            {"page_number": pages[0], "tags": ["bogus", "register_map"], "reason": "x" * 500},
            {"page_number": pages[0], "tags": ["init_sequence"], "reason": "dup"},
            {"page_number": pages[1], "tags": ["irrelevant", "bus_protocol"], "reason": "mixed"},
            {"page_number": pages[2], "tags": ["bogus"], "reason": "no valid tags"},
            "garbage",
        ]
        return {"pages": entries}

    client = FakeEmberClient(messy)
    result = await run(client, pdf, tmp_path, window_size=10)
    by_page = {p.page_number: p for p in result.pages}
    assert set(by_page) == set(range(1, 31))
    assert by_page[1].tags == ["register_map", "init_sequence"]
    assert len(by_page[1].reason) == 200
    assert by_page[2].tags == ["bus_protocol"]
    assert by_page[3].tags == ["irrelevant"]
    assert by_page[4].reason == triage.NOT_RETURNED_REASON
    assert result.kept_pages == [1, 2, 11, 12, 21, 22]


async def test_text_response_with_fences(pdf, tmp_path):
    import json

    client = FakeEmberClient(lambda call: "```json\n" + json.dumps(truthful(call)) + "\n```")
    result = await run(client, pdf, tmp_path)
    assert result.kept_pages == [5, 6, 7]


async def test_checkpoint_skips_api_and_force_reruns(pdf, tmp_path):
    first = await run(FakeEmberClient(truthful), pdf, tmp_path)
    again = FakeEmberClient(truthful)
    second = await run(again, pdf, tmp_path)
    assert again.calls == [] and again.rejected == []
    assert second == first
    forced = FakeEmberClient(truthful)
    await run(forced, pdf, tmp_path, force=True)
    assert len(forced.calls) == 3


async def test_invalid_checkpoint_is_ignored(pdf, tmp_path):
    ckpt = tmp_path / "work" / "demo_chip" / "triage.json"
    ckpt.parent.mkdir(parents=True)
    ckpt.write_text("{not json")
    client = FakeEmberClient(truthful)
    result = await run(client, pdf, tmp_path)
    assert len(client.calls) == 3
    assert TriageResult.model_validate_json(ckpt.read_text()) == result


def test_partition_windows():
    assert triage.partition_windows(25, 12) == [list(range(1, 13)), list(range(13, 25)), [25]]
    assert triage.split_half([1, 2, 3]) == ([1, 2], [3])
    with pytest.raises(ValueError):
        triage.partition_windows(5, 0)
