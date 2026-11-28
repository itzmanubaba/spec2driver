"""Stage 4 closed-loop `xhigh` self-healer (spec 05 §3).

All collaborators are injected so the loop is fully testable offline:
- `client`: anything exposing `async create_response(...)` (production: `ember_client.EmberClient`).
- `verify`: async `(chip_id, ir, crate_dir) -> VerifyReport` (production: `verifier.averify_chip`).
- `ledger`: anything exposing `spent_by_stage() -> dict[str, float]` (production: `ledger.BudgetLedger`).
- `render_png`, `build_repair_prefix`, `build_repair_user_message`: default to lazy imports of
  `pdf_tools.render_page_png_bytes`, `prompts.build_repair_prefix`, `prompts.build_repair_user_message`.

The healer never talks to the network itself; every model call goes through `client.create_response`, which is
where the BudgetLedger reservation / pre-flight guard live. `BudgetExceededError` is always propagated.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from spec2driver import config
from spec2driver.healer_patch import apply_patch, ir_slice, localize_pages
from spec2driver.models import RegisterMapIR, RepairPatch, VerificationFailure, VerifyReport, load_schema

log = logging.getLogger(__name__)

MAX_RETRIES = 2
REPAIR_DPI = 200
REPAIR_EFFORT = "xhigh"
REPAIR_MAX_OUTPUT_TOKENS = config.MAX_OUTPUT_TOKENS["repair"]  # 24576
DEMO_FAULT_TAG = "[DEMO FAULT INJECTION]"

# Errors raised by the client that count as a failed attempt (not fatal). Matched by class name so this module
# does not hard-depend on `ember_client` being importable.
_RECOVERABLE_CLIENT_ERRORS = frozenset({"EmberAPIError", "ContextBudgetError"})

VerifyFn = Callable[[str, RegisterMapIR, Path], Awaitable[VerifyReport]]
RenderFn = Callable[..., bytes]


class _Ledger(Protocol):
    def spent_by_stage(self) -> dict[str, float]: ...


@dataclass
class HealOutcome:
    ir: RegisterMapIR
    report: VerifyReport
    attempts: int = 0
    healed_on_attempt: int | None = None
    repair_budget_capped: bool = False
    diagnoses: list[str] = field(default_factory=list)
    demo_fault_injected: bool = False

    @property
    def healed(self) -> bool:
        return self.healed_on_attempt is not None


def is_budget_exceeded(exc: BaseException) -> bool:
    """True if `exc` is (a subclass of) `ledger.BudgetExceededError`, matched by class name."""
    return any(cls.__name__ == "BudgetExceededError" for cls in type(exc).__mro__)


# --------------------------------------------------------------------------- demo fault injection


def inject_demo_fault(ir: RegisterMapIR) -> RegisterMapIR:
    """Deterministically corrupt one RW register so two of its bitfields overlap (Gate 1a must catch it).

    Picks the lowest-address RW register with >= 2 fields, sorts its fields by lsb, and extends the lowest
    field's msb up to the next field's lsb. Raises ValueError if the IR has no suitable register.
    """
    candidates = sorted(
        (r for r in ir.registers if r.access == "RW" and len(r.fields) >= 2), key=lambda r: r.address_int
    )
    if not candidates:
        raise ValueError(f"{DEMO_FAULT_TAG} no RW register with >= 2 bitfields in {ir.chip_id}")
    target = candidates[0]
    data = ir.model_dump()
    reg = next(r for r in data["registers"] if r["name"] == target.name)
    ordered = sorted(reg["fields"], key=lambda f: (f["lsb"], f["msb"]))
    low, high = ordered[0], ordered[1]
    low["msb"] = max(low["msb"], high["lsb"])
    log.warning(
        "%s %s: register %s field %s now spans [%d:%d], overlapping field %s [%d:%d]",
        DEMO_FAULT_TAG,
        ir.chip_id,
        reg["name"],
        low["name"],
        low["msb"],
        low["lsb"],
        high["name"],
        high["msb"],
        high["lsb"],
    )
    return RegisterMapIR.model_validate(data)


_inject_demo_fault = inject_demo_fault  # alias: `heal_chip` has a kwarg of the same name


# --------------------------------------------------------------------------- prompt assembly


def _default_render_png() -> RenderFn:
    from spec2driver.pdf_tools import render_page_png_bytes  # Wave 3

    return render_page_png_bytes


def _default_prefix_builder() -> Callable[[], Any]:
    from spec2driver.prompts import build_repair_prefix  # Wave 3

    return build_repair_prefix


def _default_user_builder() -> Callable[..., Any]:
    from spec2driver.prompts import build_repair_user_message  # Wave 3

    return build_repair_user_message


def _as_developer_message(prefix: Any) -> dict[str, Any]:
    if isinstance(prefix, dict):
        return prefix
    return {"role": "developer", "content": [{"type": "input_text", "text": str(prefix)}]}


def _as_user_message(msg: Any) -> dict[str, Any]:
    if isinstance(msg, dict):
        return msg
    if isinstance(msg, list):
        return {"role": "user", "content": msg}
    return {"role": "user", "content": [{"type": "input_text", "text": str(msg)}]}


async def _render_media_blocks(render_png: RenderFn, pdf_path: Path, pages: list[int]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for page in pages:
        png = await asyncio.to_thread(render_png, pdf_path, page, dpi=REPAIR_DPI, grayscale=True)
        b64 = base64.b64encode(png).decode("ascii")
        blocks.append({"type": "input_text", "text": f"Page {page}:"})
        blocks.append({"type": "input_image", "image_url": f"data:image/png;base64,{b64}"})
    return blocks


def _parse_patch(resp: Any) -> RepairPatch:
    parsed = getattr(resp, "parsed", None)
    if parsed is None:
        parsed = json.loads(getattr(resp, "text", "") or "")
    return RepairPatch.model_validate(parsed)


# --------------------------------------------------------------------------- repair loop


async def heal_chip_detailed(
    client: Any,
    *,
    ir: RegisterMapIR,
    report: VerifyReport,
    pdf_path: Path,
    crate_dir: Path,
    page_count: int,
    verify: VerifyFn,
    ledger: _Ledger | None,
    max_retries: int = MAX_RETRIES,
    render_png: RenderFn | None = None,
    build_repair_prefix: Callable[[], Any] | None = None,
    build_repair_user_message: Callable[..., Any] | None = None,
    inject_demo_fault: bool = False,
) -> HealOutcome:
    chip_id = ir.chip_id
    outcome = HealOutcome(ir=ir, report=report)

    if inject_demo_fault:
        outcome.ir = _inject_demo_fault(ir)
        outcome.demo_fault_injected = True
        outcome.report = await verify(chip_id, outcome.ir, crate_dir)
        log.warning("%s %s: post-injection gates 1a=%s 1b=%s 2=%s", DEMO_FAULT_TAG, chip_id,
                    outcome.report.gate1a_pass, outcome.report.gate1b_pass, outcome.report.gate2_pass)

    if outcome.report.all_passed:
        return outcome

    render = render_png or _default_render_png()
    prefix_builder = build_repair_prefix or _default_prefix_builder()
    user_builder = build_repair_user_message or _default_user_builder()
    schema = load_schema("RepairPatch")

    for attempt in range(1, max_retries + 1):
        if ledger is not None:
            spent = float(ledger.spent_by_stage().get("repair", 0.0))
            if spent >= config.REPAIR_BUDGET_CAP_USD:
                outcome.repair_budget_capped = True
                log.warning("%s: repair budget capped (repair spend $%.4f >= $%.2f); skipping repair",
                            chip_id, spent, config.REPAIR_BUDGET_CAP_USD)
                break

        outcome.attempts = attempt
        failures: list[VerificationFailure] = list(outcome.report.failures)
        pages = localize_pages(outcome.ir, failures, page_count)
        slice_json = json.dumps(ir_slice(outcome.ir, failures), indent=2, sort_keys=True)
        media = await _render_media_blocks(render, pdf_path, pages)
        input_msgs = [
            _as_developer_message(prefix_builder()),
            _as_user_message(
                user_builder(failures=failures, ir_slice_json=slice_json, pages=pages, media_blocks=media)
            ),
        ]
        log.info("%s: repair attempt %d/%d on pages %s (%d failures)", chip_id, attempt, max_retries, pages,
                 len(failures))

        try:
            resp = await client.create_response(
                chip_id=chip_id,
                stage="repair",
                effort=REPAIR_EFFORT,
                input=input_msgs,
                schema_name="RepairPatch",
                json_schema=schema,
                max_output_tokens=REPAIR_MAX_OUTPUT_TOKENS,
                pages=pages,
                ingest_mode="png",
            )
        except Exception as exc:
            if is_budget_exceeded(exc) or type(exc).__name__ not in _RECOVERABLE_CLIENT_ERRORS:
                raise
            log.warning("%s: repair attempt %d client error: %s", chip_id, attempt, exc)
            outcome.report = outcome.report.model_copy(update={"repair_attempts": attempt})
            continue

        try:
            patch = _parse_patch(resp)
            new_ir = apply_patch(outcome.ir, patch)
        except (ValidationError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
            log.warning("%s: repair attempt %d produced an invalid/inapplicable patch: %s", chip_id, attempt, exc)
            outcome.report = outcome.report.model_copy(update={"repair_attempts": attempt})
            continue

        outcome.diagnoses.append(patch.diagnosis)
        log.info("%s: attempt %d diagnosis: %s", chip_id, attempt, patch.diagnosis)
        new_report = await verify(chip_id, new_ir, crate_dir)
        outcome.ir = new_ir
        healed = attempt if new_report.all_passed else None
        outcome.report = new_report.model_copy(update={"repair_attempts": attempt, "healed_on_attempt": healed})
        if healed is not None:
            outcome.healed_on_attempt = attempt
            log.info("%s: healed on attempt %d", chip_id, attempt)
            break

    return outcome


async def heal_chip(
    client: Any,
    *,
    ir: RegisterMapIR,
    report: VerifyReport,
    pdf_path: Path,
    crate_dir: Path,
    page_count: int,
    verify: VerifyFn,
    ledger: _Ledger | None,
    max_retries: int = MAX_RETRIES,
    render_png: RenderFn | None = None,
    build_repair_prefix: Callable[[], Any] | None = None,
    build_repair_user_message: Callable[..., Any] | None = None,
    inject_demo_fault: bool = False,
) -> tuple[RegisterMapIR, VerifyReport]:
    """Interface-contract wrapper around `heal_chip_detailed` returning `(ir, report)`."""
    out = await heal_chip_detailed(
        client,
        ir=ir,
        report=report,
        pdf_path=pdf_path,
        crate_dir=crate_dir,
        page_count=page_count,
        verify=verify,
        ledger=ledger,
        max_retries=max_retries,
        render_png=render_png,
        build_repair_prefix=build_repair_prefix,
        build_repair_user_message=build_repair_user_message,
        inject_demo_fault=inject_demo_fault,
    )
    return out.ir, out.report
