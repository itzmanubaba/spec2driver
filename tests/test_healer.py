from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from spec2driver import config
from spec2driver.healer import heal_chip, heal_chip_detailed, inject_demo_fault
from spec2driver.models import RegisterMapIR, VerificationFailure, VerifyReport, load_schema


class BudgetExceededError(RuntimeError):
    pass


class FakeResp:
    def __init__(self, parsed: Any = None, text: str = "") -> None:
        self.parsed = parsed
        self.text = text


class FakeClient:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def create_response(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


class FakeLedger:
    def __init__(self, repair: float = 0.0) -> None:
        self.repair = repair

    def spent_by_stage(self) -> dict[str, float]:
        return {"repair": self.repair, "extract": 0.5}


def overlap_failures(ir: RegisterMapIR) -> list[VerificationFailure]:
    """Inline minimal Gate 1a overlap check (independent of invariants.py)."""
    out = []
    for reg in ir.registers:
        used: dict[int, str] = {}
        for f in reg.fields:
            for bit in range(f.lsb, f.msb + 1):
                if bit in used:
                    out.append(VerificationFailure(gate="gate1a", register_name=reg.name,
                                                   source_page=reg.source_page,
                                                   error_text=f"{f.name} overlaps {used[bit]} at bit {bit}"))
                    break
                used[bit] = f.name
    return out


def make_verify(log: list[RegisterMapIR] | None = None):
    async def verify(chip_id: str, ir: RegisterMapIR, crate_dir: Path) -> VerifyReport:
        if log is not None:
            log.append(ir)
        fails = overlap_failures(ir)
        return VerifyReport(chip_id=chip_id, gate1a_pass=not fails, gate1b_pass=not fails, gate2_pass=not fails,
                            failures=fails)

    return verify


def fake_render(pdf_path: Path, page: int, *, dpi: int, grayscale: bool) -> bytes:
    assert dpi == 200 and grayscale
    return f"PNG{page}".encode()


def prefix() -> str:
    return "STATIC REPAIR PREFIX"


def user_msg(*, failures: list[VerificationFailure], ir_slice_json: str, pages: list[int], media_blocks: list[dict]) -> dict:
    return {"role": "user", "content": [
        {"type": "input_text", "text": json.dumps([f.model_dump() for f in failures])},
        {"type": "input_text", "text": ir_slice_json},
        *media_blocks,
    ]}


@pytest.fixture
def good_ir(sample_ir_dict: dict[str, Any]) -> RegisterMapIR:
    return RegisterMapIR.model_validate(sample_ir_dict)


@pytest.fixture
def broken_ir(sample_ir_dict: dict[str, Any]) -> RegisterMapIR:
    d = copy.deepcopy(sample_ir_dict)
    d["registers"][1]["fields"][0]["lsb"] = 3  # osrs_t [7:3] overlaps osrs_p [4:2]
    return RegisterMapIR.model_validate(d)


def good_patch(sample_ir_dict: dict[str, Any], diagnosis: str = "fixed osrs_t span") -> dict[str, Any]:
    return {
        "diagnosis": diagnosis,
        "upsert_registers": [copy.deepcopy(sample_ir_dict["registers"][1])],
        "delete_register_addresses": [],
        "updated_bus": None,
        "updated_chip_id_check": None,
        "updated_init_sequence": None,
    }


def noop_patch() -> dict[str, Any]:
    return {"diagnosis": "no change", "upsert_registers": [], "delete_register_addresses": [],
            "updated_bus": None, "updated_chip_id_check": None, "updated_init_sequence": None}


async def _run(client, ir, ledger=None, **kw):
    verify = make_verify()
    report = await verify(ir.chip_id, ir, Path("/tmp/crate"))
    return await heal_chip_detailed(
        client, ir=ir, report=report, pdf_path=Path("/tmp/x.pdf"), crate_dir=Path("/tmp/crate"), page_count=60,
        verify=kw.pop("verify", verify), ledger=ledger or FakeLedger(), render_png=fake_render,
        build_repair_prefix=prefix, build_repair_user_message=user_msg, **kw,
    )


async def test_already_passing_returns_immediately(good_ir):
    client = FakeClient([])
    out = await _run(client, good_ir)
    assert out.report.all_passed and out.attempts == 0 and client.calls == []


async def test_heal_on_attempt_1(broken_ir, sample_ir_dict):
    client = FakeClient([FakeResp(good_patch(sample_ir_dict))])
    out = await _run(client, broken_ir)
    assert out.report.all_passed
    assert out.healed_on_attempt == 1 and out.report.healed_on_attempt == 1 and out.report.repair_attempts == 1
    assert out.diagnoses == ["fixed osrs_t span"]
    assert len(client.calls) == 1


async def test_heal_on_attempt_2(broken_ir, sample_ir_dict):
    client = FakeClient([FakeResp(noop_patch()), FakeResp(good_patch(sample_ir_dict))])
    out = await _run(client, broken_ir)
    assert out.healed_on_attempt == 2 and out.report.repair_attempts == 2 and out.report.all_passed
    assert len(client.calls) == 2


async def test_exhaust_retries(broken_ir):
    client = FakeClient([FakeResp(noop_patch()), FakeResp(noop_patch()), FakeResp(noop_patch())])
    _ir, report = await heal_chip(
        client, ir=broken_ir, report=await make_verify()("demo_sensor", broken_ir, Path("/c")),
        pdf_path=Path("/x.pdf"), crate_dir=Path("/c"), page_count=60, verify=make_verify(), ledger=FakeLedger(),
        render_png=fake_render, build_repair_prefix=prefix, build_repair_user_message=user_msg,
    )
    assert not report.all_passed and report.repair_attempts == 2 and report.healed_on_attempt is None
    assert len(client.calls) == 2  # max_retries=2


async def test_budget_capped_makes_zero_calls(broken_ir):
    client = FakeClient([])
    out = await _run(client, broken_ir, ledger=FakeLedger(repair=config.REPAIR_BUDGET_CAP_USD))
    assert out.repair_budget_capped and client.calls == [] and out.attempts == 0
    assert not out.report.all_passed


async def test_invalid_patch_json_counts_as_failed_attempt(broken_ir, sample_ir_dict):
    bad_shape = {"diagnosis": "x"}  # missing required keys
    client = FakeClient([FakeResp(None, text="{not json"), FakeResp(bad_shape)])
    out = await _run(client, broken_ir)
    assert out.attempts == 2 and out.report.repair_attempts == 2 and not out.report.all_passed
    client2 = FakeClient([FakeResp(None, text="garbage"), FakeResp(good_patch(sample_ir_dict))])
    out2 = await _run(client2, broken_ir)
    assert out2.healed_on_attempt == 2


async def test_inapplicable_patch_counts_as_failed(broken_ir, sample_ir_dict):
    patch = good_patch(sample_ir_dict)
    patch["delete_register_addresses"] = ["0xD0", "0xF4"]
    patch["upsert_registers"] = []  # deletes every register -> RegisterMapIR min_length=1 ValidationError
    client = FakeClient([FakeResp(patch), FakeResp(good_patch(sample_ir_dict))])
    out = await _run(client, broken_ir)
    assert out.healed_on_attempt == 2


async def test_request_kwargs_and_localization(broken_ir, sample_ir_dict):
    client = FakeClient([FakeResp(good_patch(sample_ir_dict))])
    await _run(client, broken_ir)
    call = client.calls[0]
    assert call["chip_id"] == "demo_sensor"
    assert call["stage"] == "repair" and call["effort"] == "xhigh"
    assert call["max_output_tokens"] == 24576
    assert call["schema_name"] == "RepairPatch" and call["json_schema"] == load_schema("RepairPatch")
    assert call["ingest_mode"] == "png"
    assert call["pages"] == [28, 29, 30]  # CTRL_MEAS on page 29 ± 1
    dev, user = call["input"]
    assert dev["role"] == "developer" and dev["content"][0]["text"] == "STATIC REPAIR PREFIX"
    texts = [b["text"] for b in user["content"] if b["type"] == "input_text"]
    assert "Page 28:" in texts and "Page 29:" in texts and "Page 30:" in texts
    images = [b for b in user["content"] if b["type"] == "input_image"]
    assert len(images) == 3 and images[0]["image_url"].startswith("data:image/png;base64,")
    assert "CTRL_MEAS" in texts[1] and "overlaps" in texts[0]


async def test_recoverable_client_error_then_success(broken_ir, sample_ir_dict):
    class EmberAPIError(RuntimeError):
        pass

    client = FakeClient([EmberAPIError("500"), FakeResp(good_patch(sample_ir_dict))])
    out = await _run(client, broken_ir)
    assert out.healed_on_attempt == 2


async def test_budget_exceeded_propagates(broken_ir):
    client = FakeClient([BudgetExceededError("cap")])
    with pytest.raises(BudgetExceededError):
        await _run(client, broken_ir)


def test_inject_demo_fault_creates_overlap(good_ir, caplog):
    assert overlap_failures(good_ir) == []
    with caplog.at_level("WARNING"):
        bad = inject_demo_fault(good_ir)
    fails = overlap_failures(bad)
    assert fails and fails[0].register_name == "CTRL_MEAS"
    assert "[DEMO FAULT INJECTION]" in caplog.text
    assert inject_demo_fault(good_ir) == bad  # deterministic
    assert good_ir.registers[1].fields[2].msb == 1  # input untouched


def test_inject_demo_fault_requires_rw_register(sample_ir_dict):
    d = copy.deepcopy(sample_ir_dict)
    d["registers"][1]["access"] = "RO"
    with pytest.raises(ValueError, match="DEMO FAULT"):
        inject_demo_fault(RegisterMapIR.model_validate(d))


async def test_heal_with_inject_demo_fault_flag(good_ir, sample_ir_dict):
    seen: list[RegisterMapIR] = []
    client = FakeClient([FakeResp(good_patch(sample_ir_dict))])
    out = await _run(client, good_ir, verify=make_verify(seen), inject_demo_fault=True)
    assert out.demo_fault_injected and out.healed_on_attempt == 1 and out.report.all_passed
    assert overlap_failures(seen[0])  # first verify saw the corrupted IR
    assert client.calls[0]["pages"] == [28, 29, 30]


async def test_heal_with_real_prompt_builders(broken_ir, sample_ir_dict):
    """Integration: default (real) prompts.build_repair_prefix / build_repair_user_message wiring."""
    from spec2driver import prompts

    client = FakeClient([FakeResp(parsed=good_patch(sample_ir_dict))])
    verify = make_verify()
    report = await verify(broken_ir.chip_id, broken_ir, Path("/tmp/crate"))
    out = await heal_chip_detailed(
        client, ir=broken_ir, report=report, pdf_path=Path("/tmp/x.pdf"), crate_dir=Path("/tmp/crate"),
        page_count=60, verify=verify, ledger=FakeLedger(), render_png=fake_render,
    )
    assert out.report.all_passed and out.healed_on_attempt == 1
    sent = client.calls[0]["input"]
    assert sent[0] == prompts.build_repair_prefix()
    assert sent[1]["role"] == "user"


# --------------------------------------------------------------------------- live (opt-in: pytest -m live)


@pytest.mark.live
@pytest.mark.cargo
def test_live_self_heal_repairs_corrupted_bme280(tmp_path):
    """Corrupt CTRL_MEAS (osrs_p overlaps osrs_t) in the verified BME280 IR; one xhigh repair must turn it green."""
    import asyncio
    import json as _json

    from spec2driver import verifier
    from spec2driver.config import REPO_ROOT, load_settings
    from spec2driver.ember_client import EmberClient
    from spec2driver.healer import heal_chip_detailed
    from spec2driver.ledger import BudgetLedger
    from spec2driver.models import RegisterMapIR

    settings = load_settings()
    if not settings.model_api_key:
        pytest.skip("MODEL_API_KEY not set")
    pdf = REPO_ROOT / "datasheets" / "pdfs" / "bme280.pdf"
    if not pdf.is_file():
        pytest.skip("bme280.pdf not fetched (scripts/fetch_datasheets.py)")

    data = _json.loads((REPO_ROOT / "ground_truth" / "bme280.json").read_text())
    reg = next(r for r in data["registers"] if r["name"] == "CTRL_MEAS")
    next(f for f in reg["fields"] if f["name"] == "osrs_p")["msb"] = 6  # [DEMO FAULT] overlaps osrs_t 7:5
    ir = RegisterMapIR.model_validate(data)
    crate = tmp_path / "bme280"
    target = settings.cargo_target_dir

    async def verify(chip_id, ir_, crate_dir):
        return await verifier.averify_chip(chip_id, ir_, crate_dir, cargo_target_dir=target)

    async def go():
        report = await verify("bme280", ir, crate)
        assert not report.gate1a_pass and report.failures[0].register_name == "CTRL_MEAS"
        ledger = BudgetLedger(settings.ledger_db, settings.trace_jsonl, settings.hard_cap_usd)
        async with EmberClient(settings, ledger) as client:
            return await heal_chip_detailed(client, ir=ir, report=report, pdf_path=pdf, crate_dir=crate,
                                            page_count=60, verify=verify, ledger=ledger)

    res = asyncio.run(go())
    assert res.report.all_passed, res.report.failures
    assert res.healed_on_attempt in (1, 2)
    fixed = next(r for r in res.ir.registers if r.name == "CTRL_MEAS")
    assert {(f.name, f.msb, f.lsb) for f in fixed.fields} >= {("osrs_t", 7, 5), ("osrs_p", 4, 2)}
