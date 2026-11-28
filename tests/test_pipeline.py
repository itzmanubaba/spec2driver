from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

import pytest

from spec2driver.models import RegisterMapIR, TriagePage, TriageResult, VerificationFailure, VerifyReport
from spec2driver.pipeline import (
    BUDGET_CAP_MSG,
    ChipJob,
    PipelineDeps,
    PipelineEvent,
    make_heal_dep,
    run_pipeline,
)


class BudgetExceededError(RuntimeError):
    pass


class Tracker:
    def __init__(self) -> None:
        self.cur = 0
        self.max = 0

    async def __aenter__(self) -> None:
        self.cur += 1
        self.max = max(self.max, self.cur)

    async def __aexit__(self, *a: Any) -> None:
        self.cur -= 1


def _job(chip_id: str) -> ChipJob:
    return ChipJob(chip_id=chip_id, part_number=chip_id.upper(), vendor="V", protocol="i2c",
                   pdf_path=Path(f"/pdfs/{chip_id}.pdf"))


class Fakes:
    """Configurable fake stage implementations."""

    def __init__(self, tmp: Path, base_ir: dict[str, Any]) -> None:
        self.tmp = tmp
        self.base_ir = base_ir
        self.api = Tracker()
        self.cargo = Tracker()
        self.fail_verify: set[str] = set()   # chips whose verify always fails
        self.heal_fixes: set[str] = set()    # chips that heal successfully
        self.raise_in_extract: dict[str, BaseException] = {}
        self.calls: dict[str, list[str]] = {"triage": [], "extract": [], "verify": [], "heal": []}
        self.workspace: list[tuple[Path, list[str]]] = []
        self.healed: set[str] = set()

    async def triage(self, job: ChipJob) -> TriageResult:
        async with self.api:
            self.calls["triage"].append(job.chip_id)
            await asyncio.sleep(0.01)
            return TriageResult(chip_id=job.chip_id, page_count=40, kept_pages=[27, 29],
                                pages=[TriagePage(page_number=27, tags=["register_map"], reason="map")])

    async def extract(self, job: ChipJob, triage: TriageResult) -> RegisterMapIR:
        async with self.api:
            self.calls["extract"].append(job.chip_id)
            await asyncio.sleep(0.01)
            if job.chip_id in self.raise_in_extract:
                raise self.raise_in_extract[job.chip_id]
            d = copy.deepcopy(self.base_ir)
            d["chip_id"] = job.chip_id
            return RegisterMapIR.model_validate(d)

    async def verify(self, chip_id: str, ir: RegisterMapIR, crate_dir: Path) -> VerifyReport:
        async with self.cargo:
            self.calls["verify"].append(chip_id)
            crate_dir.mkdir(parents=True, exist_ok=True)
            (crate_dir / "Cargo.toml").write_text("[package]\n")
            await asyncio.sleep(0.01)
            ok = chip_id not in self.fail_verify or chip_id in self.healed
            fails = [] if ok else [VerificationFailure(gate="gate2", register_name="ID", error_text="bad id")]
            return VerifyReport(chip_id=chip_id, gate1a_pass=True, gate1b_pass=True, gate2_pass=ok,
                                failures=fails)

    async def heal(self, job, ir, report, crate_dir, page_count, verify):
        self.calls["heal"].append(job.chip_id)
        assert page_count == 40
        if job.chip_id in self.heal_fixes:
            self.healed.add(job.chip_id)
            new = await verify(job.chip_id, ir, crate_dir)
            return ir, new.model_copy(update={"repair_attempts": 1, "healed_on_attempt": 1}), 1
        return ir, report.model_copy(update={"repair_attempts": 2}), None

    async def page_count(self, job: ChipJob) -> int:
        return 40

    def write_workspace(self, crates_dir: Path, members: list[str]) -> None:
        self.workspace.append((crates_dir, members))

    def deps(self) -> PipelineDeps:
        return PipelineDeps(
            triage=self.triage, extract=self.extract, verify=self.verify, heal=self.heal,
            page_count=self.page_count, work_dir=self.tmp / "work", crates_dir=self.tmp / "crates",
            failed_dir=self.tmp / "failed", write_workspace=self.write_workspace,
            chip_cost=lambda c: 0.001,
        )


@pytest.fixture
def fakes(tmp_path: Path, sample_ir_dict: dict[str, Any]) -> Fakes:
    return Fakes(tmp_path, sample_ir_dict)


async def test_concurrency_limits_respected(fakes: Fakes):
    jobs = [_job(f"chip{i}") for i in range(10)]
    out = await run_pipeline(jobs, deps=fakes.deps(), concurrency=3, cargo_concurrency=2)
    assert all(o.passed for o in out)
    assert 1 < fakes.api.max <= 3
    assert 1 < fakes.cargo.max <= 2
    assert all(o.wall_s > 0 for o in out)


async def test_cargo_semaphore_applies_to_heal_verify(fakes: Fakes):
    jobs = [_job(f"chip{i}") for i in range(6)]
    fakes.fail_verify = {j.chip_id for j in jobs}
    fakes.heal_fixes = set(fakes.fail_verify)
    out = await run_pipeline(jobs, deps=fakes.deps(), concurrency=6, cargo_concurrency=1)
    assert fakes.cargo.max == 1
    assert all(o.passed and o.healed_on_attempt == 1 for o in out)


async def test_failure_isolation_and_failed_dir(fakes: Fakes):
    fakes.raise_in_extract = {"boom": RuntimeError("extract exploded")}
    fakes.fail_verify = {"bad", "fixme"}
    fakes.heal_fixes = {"fixme"}
    deps = fakes.deps()
    stale = deps.failed_dir / "bad" / "old.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale")
    out = {o.chip_id: o for o in await run_pipeline([_job(c) for c in ("ok", "boom", "bad", "fixme")], deps=deps)}

    assert out["ok"].passed and not out["ok"].healed
    assert not out["boom"].passed and "extract exploded" in (out["boom"].error or "")
    assert not out["bad"].passed and "bad id" in (out["bad"].error or "")
    assert out["fixme"].passed and out["fixme"].healed_on_attempt == 1

    assert not (deps.crates_dir / "bad").exists()
    assert (deps.failed_dir / "bad" / "Cargo.toml").exists() and not stale.exists()
    assert (deps.failed_dir / "bad" / "ir.json").exists()
    assert (deps.crates_dir / "ok" / "ir.json").exists()
    assert RegisterMapIR.model_validate_json((deps.crates_dir / "fixme" / "ir.json").read_text()).chip_id == "fixme"

    for chip, passed in (("ok", True), ("bad", False), ("fixme", True)):
        rep = VerifyReport.model_validate_json((deps.work_dir / chip / "verify_report.json").read_text())
        assert rep.all_passed is passed
    assert not list(deps.work_dir.rglob("*.tmp"))
    assert fakes.workspace == [(deps.crates_dir, ["fixme", "ok"])]


async def test_checkpoint_skip_and_force(fakes: Fakes):
    deps = fakes.deps()
    await run_pipeline([_job("a")], deps=deps)
    assert fakes.calls["verify"] == ["a"]
    out = await run_pipeline([_job("a")], deps=deps)
    assert out[0].passed and out[0].skipped_checkpoint and fakes.calls["verify"] == ["a"]
    assert fakes.workspace[-1][1] == ["a"]
    await run_pipeline([_job("a")], deps=deps, force=True)
    assert fakes.calls["verify"] == ["a", "a"]


async def test_checkpoint_not_used_when_report_failed(fakes: Fakes):
    fakes.fail_verify = {"a"}
    deps = fakes.deps()
    await run_pipeline([_job("a")], deps=deps)
    fakes.fail_verify = set()
    out = await run_pipeline([_job("a")], deps=deps)
    assert out[0].passed and not out[0].skipped_checkpoint
    assert len(fakes.calls["verify"]) == 2
    assert not (deps.failed_dir / "a").exists()  # promoted back out of failed


async def test_budget_error_stops_scheduling(fakes: Fakes):
    fakes.raise_in_extract = {"c0": BudgetExceededError("cap hit")}
    jobs = [_job(f"c{i}") for i in range(5)]
    out = await run_pipeline(jobs, deps=fakes.deps(), concurrency=1)
    assert all(not o.passed for o in out)
    assert "BudgetExceededError" in (out[0].error or "")
    assert [o.error for o in out[1:]] == [BUDGET_CAP_MSG] * 4
    assert fakes.calls["triage"] == ["c0"]
    assert fakes.workspace[-1][1] == []


async def test_budget_error_lets_in_flight_finish(fakes: Fakes):
    fakes.raise_in_extract = {"c0": BudgetExceededError("cap hit")}
    jobs = [_job(f"c{i}") for i in range(4)]
    out = {o.chip_id: o for o in await run_pipeline(jobs, deps=fakes.deps(), concurrency=2)}
    # c1 was admitted alongside c0 and finishes; c2/c3 never start
    assert out["c1"].passed
    assert out["c2"].error == BUDGET_CAP_MSG and out["c3"].error == BUDGET_CAP_MSG
    assert sorted(fakes.calls["triage"]) == ["c0", "c1"]


async def test_events_emitted_in_order(fakes: Fakes):
    fakes.fail_verify = {"h"}
    fakes.heal_fixes = {"h"}
    events: list[PipelineEvent] = []

    async def on_event(ev: PipelineEvent) -> None:
        events.append(ev)

    await run_pipeline([_job("h"), _job("x")], deps=fakes.deps(), on_event=on_event)
    h = [e for e in events if e.chip_id == "h"]
    assert [e.stage for e in h] == ["queued", "triage", "extract", "codegen", "verify", "repair", "done"]
    assert [e.effort for e in h] == [None, "minimal", "low", None, None, "xhigh", None]
    assert h[2].pages_kept == 2 and h[2].pages_total == 40
    assert h[5].gate2 is False and h[-1].gate2 is True and h[-1].retries == 1
    assert h[-1].cost_usd == pytest.approx(0.001)
    x = [e.stage for e in events if e.chip_id == "x"]
    assert x == ["queued", "triage", "extract", "codegen", "verify", "done"]


async def test_failed_event_carries_error_and_sync_callback(fakes: Fakes):
    fakes.raise_in_extract = {"z": ValueError("nope")}
    events: list[PipelineEvent] = []
    await run_pipeline([_job("z")], deps=fakes.deps(), on_event=events.append)
    assert events[-1].stage == "failed" and "nope" in (events[-1].error or "")


async def test_make_heal_dep_wires_healer(fakes: Fakes, sample_ir_dict: dict[str, Any]):
    patch = {"diagnosis": "fix id", "upsert_registers": [], "delete_register_addresses": [],
             "updated_bus": None, "updated_chip_id_check": None, "updated_init_sequence": None}

    class Client:
        calls = 0

        async def create_response(self, **kw):
            Client.calls += 1
            fakes.healed.add(kw["chip_id"])

            class R:
                parsed = patch
                text = ""
            return R()

    class Ledger:
        def spent_by_stage(self):
            return {}

    fakes.fail_verify = {"m"}
    deps = fakes.deps()
    deps.heal = make_heal_dep(
        Client(), Ledger(), render_png=lambda p, n, dpi, grayscale: b"x",
        build_repair_prefix=lambda: "P", build_repair_user_message=lambda **kw: {"role": "user", "content": kw["media_blocks"]},
    )
    out = await run_pipeline([_job("m")], deps=deps)
    assert out[0].passed and out[0].healed_on_attempt == 1 and Client.calls == 1
    assert out[0].report is not None and out[0].report.repair_attempts == 1
