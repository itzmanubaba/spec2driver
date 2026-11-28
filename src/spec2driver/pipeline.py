"""Async multi-chip pipeline orchestrator (spec 00 §3-§4, spec 05 §3, spec 07 worker table).

Per chip: triage -> extract -> codegen+verify -> (heal if failing) -> promote.
- API stages run under `asyncio.Semaphore(concurrency)`; every verify (including those issued by the healer)
  runs under a separate `asyncio.Semaphore(cargo_concurrency)`.
- Passing crates stay in `crates_dir/<chip>` with `ir.json`; failing crates are moved to `failed_dir/<chip>`.
- `work_dir/<chip>/verify_report.json` is always written atomically.
- One chip's exception never kills the others. A `BudgetExceededError` (matched by class name) is fatal for
  scheduling: chips not yet started are marked failed with "budget cap reached"; in-flight chips finish.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from spec2driver.healer import heal_chip_detailed, is_budget_exceeded
from spec2driver.models import RegisterMapIR, TriageResult, VerifyReport

log = logging.getLogger(__name__)

StageName = Literal["queued", "triage", "extract", "codegen", "verify", "repair", "done", "failed"]
BUDGET_CAP_MSG = "budget cap reached"

STAGE_EFFORT: dict[str, str | None] = {
    "queued": None,
    "triage": "minimal",
    "extract": "low",
    "codegen": None,
    "verify": None,
    "repair": "xhigh",
    "done": None,
    "failed": None,
}

VerifyFn = Callable[[str, RegisterMapIR, Path], Awaitable[VerifyReport]]


@dataclass(frozen=True)
class ChipJob:
    chip_id: str
    part_number: str
    vendor: str
    protocol: str
    pdf_path: Path


@dataclass
class PipelineDeps:
    """Injected collaborators. All callables are async except `write_workspace` and `chip_cost`.

    `heal(job, ir, report, crate_dir, page_count, verify)` receives the pipeline's cargo-semaphore-guarded
    `verify` as its last argument and returns `(ir, report, healed_on_attempt | None)`.
    """

    triage: Callable[[ChipJob], Awaitable[TriageResult]]
    extract: Callable[[ChipJob, TriageResult], Awaitable[RegisterMapIR]]
    verify: VerifyFn
    heal: Callable[..., Awaitable[tuple[RegisterMapIR, VerifyReport, int | None]]]
    page_count: Callable[[ChipJob], Awaitable[int]]
    work_dir: Path
    crates_dir: Path
    failed_dir: Path
    write_workspace: Callable[[Path, list[str]], None]
    chip_cost: Callable[[str], float] | None = None


@dataclass
class ChipStatus:
    chip_id: str
    stage: StageName = "queued"
    effort: str | None = None
    pages_kept: int | None = None
    pages_total: int | None = None
    gate1a: bool | None = None
    gate1b: bool | None = None
    gate2: bool | None = None
    retries: int = 0
    cost_usd: float = 0.0
    error: str | None = None


@dataclass(frozen=True)
class PipelineEvent:
    chip_id: str
    stage: StageName
    effort: str | None
    pages_kept: int | None
    pages_total: int | None
    gate1a: bool | None
    gate1b: bool | None
    gate2: bool | None
    retries: int
    cost_usd: float
    error: str | None
    timestamp: float = field(default_factory=time.time)

    @classmethod
    def from_status(cls, st: ChipStatus) -> PipelineEvent:
        return cls(st.chip_id, st.stage, st.effort, st.pages_kept, st.pages_total, st.gate1a, st.gate1b,
                   st.gate2, st.retries, st.cost_usd, st.error)


@dataclass
class ChipOutcome:
    chip_id: str
    passed: bool
    report: VerifyReport | None = None
    ir: RegisterMapIR | None = None
    healed_on_attempt: int | None = None
    error: str | None = None
    wall_s: float = 0.0
    pages_kept: int | None = None
    pages_total: int | None = None
    skipped_checkpoint: bool = False
    crate_path: Path | None = None

    @property
    def healed(self) -> bool:
        return self.healed_on_attempt is not None


# --------------------------------------------------------------------------- helpers


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_report(path: Path) -> VerifyReport | None:
    try:
        return VerifyReport.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load_ir(path: Path) -> RegisterMapIR | None:
    try:
        return RegisterMapIR.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _replace_dir(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))


def staging_dir(deps: PipelineDeps, chip_id: str) -> Path:
    """Crates are generated/verified OUTSIDE `crates_dir`: cargo hard-errors on a crate that sits under a
    `[workspace]` manifest whose `members` do not list it yet."""
    return deps.work_dir / chip_id / "crate"


def _promote(deps: PipelineDeps, chip_id: str, ir: RegisterMapIR, report: VerifyReport) -> Path:
    staged = staging_dir(deps, chip_id)
    crate = deps.crates_dir / chip_id
    failed = deps.failed_dir / chip_id
    if report.all_passed:
        if staged.is_dir():
            _replace_dir(staged, crate)
        atomic_write_json(crate / "ir.json", ir.model_dump(mode="json"))
        if failed.exists():
            shutil.rmtree(failed)
        return crate
    if staged.is_dir():
        _replace_dir(staged, failed)
    elif failed.exists():
        shutil.rmtree(failed)
    if crate.exists():
        shutil.rmtree(crate)
    atomic_write_json(failed / "ir.json", ir.model_dump(mode="json"))
    return failed


async def _emit(on_event: Callable[[PipelineEvent], Any] | None, st: ChipStatus) -> None:
    if on_event is None:
        return
    try:
        res = on_event(PipelineEvent.from_status(st))
        if inspect.isawaitable(res):
            await res
    except Exception:  # a broken UI callback must never break the pipeline
        log.exception("on_event callback failed for %s", st.chip_id)


# --------------------------------------------------------------------------- orchestrator


async def run_pipeline(
    jobs: list[ChipJob],
    *,
    deps: PipelineDeps,
    concurrency: int = 6,
    cargo_concurrency: int = 2,
    force: bool = False,
    on_event: Callable[[PipelineEvent], Any] | None = None,
    demo_fault_chips: frozenset[str] = frozenset(),
) -> list[ChipOutcome]:
    """Run all jobs; `demo_fault_chips` are routed through `deps.heal` even when green (for --inject-demo-fault)."""
    if concurrency < 1 or cargo_concurrency < 1:
        raise ValueError("concurrency and cargo_concurrency must be >= 1")
    api_sem = asyncio.Semaphore(concurrency)
    cargo_sem = asyncio.Semaphore(cargo_concurrency)
    budget_stop = asyncio.Event()
    statuses = {job.chip_id: ChipStatus(job.chip_id) for job in jobs}

    async def guarded_verify(chip_id: str, ir: RegisterMapIR, crate_dir: Path) -> VerifyReport:
        async with cargo_sem:
            return await deps.verify(chip_id, ir, crate_dir)

    async def set_stage(st: ChipStatus, stage: StageName, **updates: Any) -> None:
        st.stage = stage
        st.effort = STAGE_EFFORT[stage]
        for k, v in updates.items():
            setattr(st, k, v)
        if deps.chip_cost is not None:
            try:
                st.cost_usd = float(deps.chip_cost(st.chip_id))
            except Exception:
                log.exception("chip_cost failed for %s", st.chip_id)
        await _emit(on_event, st)

    def apply_report(st: ChipStatus, report: VerifyReport) -> None:
        st.gate1a, st.gate1b, st.gate2 = report.gate1a_pass, report.gate1b_pass, report.gate2_pass
        st.retries = report.repair_attempts

    async def run_one(job: ChipJob) -> ChipOutcome:
        st = statuses[job.chip_id]
        out = ChipOutcome(chip_id=job.chip_id, passed=False)
        t0 = time.perf_counter()
        report_path = deps.work_dir / job.chip_id / "verify_report.json"
        final_dir = deps.crates_dir / job.chip_id
        crate_dir = staging_dir(deps, job.chip_id)
        try:
            async with api_sem:
                if budget_stop.is_set():
                    out.error = BUDGET_CAP_MSG
                    await set_stage(st, "failed", error=BUDGET_CAP_MSG)
                    return out
                await set_stage(st, "triage")
                triage = await deps.triage(job)
                out.pages_kept, out.pages_total = len(triage.kept_pages), triage.page_count
                await set_stage(st, "extract", pages_kept=out.pages_kept, pages_total=out.pages_total)
                ir = await deps.extract(job, triage)
            out.ir = ir

            existing = None if force else _load_report(report_path)
            if existing is not None and existing.all_passed and final_dir.is_dir():
                log.info("%s: checkpoint verify_report.json all_passed; skipping verify/heal", job.chip_id)
                out.skipped_checkpoint = True
                out.ir = _load_ir(final_dir / "ir.json") or ir
                out.report, out.passed, out.crate_path = existing, True, final_dir
                out.healed_on_attempt = existing.healed_on_attempt
                apply_report(st, existing)
                await set_stage(st, "done")
                return out

            await set_stage(st, "codegen")
            async with cargo_sem:
                await set_stage(st, "verify")
                report = await deps.verify(job.chip_id, ir, crate_dir)
            apply_report(st, report)

            if not report.all_passed or job.chip_id in demo_fault_chips:
                await set_stage(st, "repair")
                page_count = triage.page_count or await deps.page_count(job)
                async with api_sem:
                    ir, report, healed = await deps.heal(job, ir, report, crate_dir, page_count, guarded_verify)
                out.healed_on_attempt = healed
                apply_report(st, report)

            out.ir, out.report, out.passed = ir, report, report.all_passed
            atomic_write_json(report_path, report.model_dump(mode="json"))
            out.crate_path = _promote(deps, job.chip_id, ir, report)
            atomic_write_json(deps.work_dir / job.chip_id / "timing.json",
                              {"chip_id": job.chip_id, "wall_s": round(time.perf_counter() - t0, 3)})
            if report.all_passed:
                await set_stage(st, "done")
            else:
                out.error = "; ".join(f"{f.gate}: {f.error_text}" for f in report.failures)[:500] or "gates failed"
                await set_stage(st, "failed", error=out.error)
            return out
        except Exception as exc:
            if is_budget_exceeded(exc):
                budget_stop.set()
                log.error("%s: BudgetExceededError — no new chips will be scheduled: %s", job.chip_id, exc)
            else:
                log.exception("%s: pipeline failed", job.chip_id)
            out.passed = False
            out.error = f"{type(exc).__name__}: {exc}"
            await set_stage(st, "failed", error=out.error)
            return out
        finally:
            out.wall_s = time.perf_counter() - t0

    for st in statuses.values():
        await _emit(on_event, st)
    outcomes = list(await asyncio.gather(*(run_one(job) for job in jobs)))

    # Members = every promoted crate on disk (this run's passes + earlier passes). Failing chips were moved
    # to failed_dir by _promote, so a subset run (`--chips`) never shrinks or breaks the workspace.
    members = sorted(
        d.name for d in deps.crates_dir.glob("*") if (d / "Cargo.toml").is_file() and (d / "ir.json").is_file()
    ) if deps.crates_dir.is_dir() else []
    deps.write_workspace(deps.crates_dir, members)
    return outcomes


# --------------------------------------------------------------------------- production adapter


def make_heal_dep(
    client: Any, ledger: Any, *, max_retries: int = 2, inject_demo_fault: bool = False, **heal_kwargs: Any
) -> Callable[..., Awaitable[tuple[RegisterMapIR, VerifyReport, int | None]]]:
    """Adapt `healer.heal_chip_detailed` to the `PipelineDeps.heal` signature."""

    async def heal(
        job: ChipJob, ir: RegisterMapIR, report: VerifyReport, crate_dir: Path, page_count: int, verify: VerifyFn
    ) -> tuple[RegisterMapIR, VerifyReport, int | None]:
        res = await heal_chip_detailed(
            client,
            ir=ir,
            report=report,
            pdf_path=job.pdf_path,
            crate_dir=crate_dir,
            page_count=page_count,
            verify=verify,
            ledger=ledger,
            max_retries=max_retries,
            inject_demo_fault=inject_demo_fault,
            **heal_kwargs,
        )
        return res.ir, res.report, res.healed_on_attempt

    return heal


__all__ = [
    "BUDGET_CAP_MSG",
    "ChipJob",
    "ChipOutcome",
    "ChipStatus",
    "PipelineDeps",
    "PipelineEvent",
    "atomic_write_json",
    "make_heal_dep",
    "run_pipeline",
]
