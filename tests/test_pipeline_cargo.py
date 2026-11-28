"""Integration: run_pipeline with fake API stages but REAL codegen, verifier and workspace (cargo)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from spec2driver.codegen import write_workspace
from spec2driver.config import REPO_ROOT
from spec2driver.models import RegisterMapIR, TriageResult
from spec2driver.pipeline import ChipJob, PipelineDeps, run_pipeline
from spec2driver.verifier import averify_chip

pytestmark = pytest.mark.cargo
CARGO_TARGET = REPO_ROOT / "work" / "cargo_target"
GT = REPO_ROOT / "ground_truth"


def _job(chip: str) -> ChipJob:
    return ChipJob(
        chip_id=chip, part_number=chip.upper(), vendor="x", protocol="i2c", pdf_path=Path("/nonexistent.pdf")
    )


def _deps(root: Path, irs: dict[str, RegisterMapIR]) -> PipelineDeps:
    async def triage(job: ChipJob) -> TriageResult:
        return TriageResult(chip_id=job.chip_id, page_count=10, pages=[], kept_pages=[1])

    async def extract(job: ChipJob, tri: TriageResult) -> RegisterMapIR:
        return irs[job.chip_id]

    async def verify(chip_id: str, ir: RegisterMapIR, crate_dir: Path):
        return await averify_chip(chip_id, ir, crate_dir, cargo_target_dir=CARGO_TARGET)

    async def heal(job, ir, report, crate_dir, page_count, verify_fn):
        return ir, report, None

    async def page_count(job: ChipJob) -> int:
        return 10

    return PipelineDeps(
        triage=triage,
        extract=extract,
        verify=verify,
        heal=heal,
        page_count=page_count,
        work_dir=root / "work",
        crates_dir=root / "generated_crates",
        failed_dir=root / "generated_crates_failed",
        write_workspace=write_workspace,
    )


def _load(chip: str) -> RegisterMapIR:
    return RegisterMapIR.model_validate_json((GT / f"{chip}.json").read_text())


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
async def test_incremental_runs_into_existing_workspace(tmp_path: Path) -> None:
    irs = {"bme280": _load("bme280"), "ina219": _load("ina219")}
    deps = _deps(tmp_path, irs)

    first = await run_pipeline([_job("bme280")], deps=deps, cargo_concurrency=1)
    assert first[0].passed, first[0].error
    # Second run adds a chip that is NOT yet a workspace member: must verify in staging, not under the workspace.
    second = await run_pipeline([_job("ina219")], deps=deps, cargo_concurrency=1)
    assert second[0].passed, second[0].error

    ws = tmp_path / "generated_crates"
    manifest = (ws / "Cargo.toml").read_text()
    assert '"bme280"' in manifest and '"ina219"' in manifest
    assert (ws / "ina219" / "ir.json").is_file() and not (tmp_path / "work" / "ina219" / "crate").exists()
    res = subprocess.run(
        ["cargo", "test", "--workspace", "--manifest-path", str(ws / "Cargo.toml"), "-q"],
        env={**__import__("os").environ, "CARGO_TARGET_DIR": str(CARGO_TARGET)},
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert res.returncode == 0, res.stdout[-2000:] + res.stderr[-2000:]


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
async def test_failing_chip_isolated_from_workspace(tmp_path: Path) -> None:
    bad = _load("ina219").model_dump()
    bad["registers"][0]["fields"][1]["msb"] = 15  # overlap rst [15] -> Gate 1a failure
    irs = {"bme280": _load("bme280"), "ina219": RegisterMapIR.model_validate(bad)}
    out = await run_pipeline([_job("bme280"), _job("ina219")], deps=_deps(tmp_path, irs), cargo_concurrency=2)
    by = {o.chip_id: o for o in out}
    assert by["bme280"].passed and not by["ina219"].passed
    assert (tmp_path / "generated_crates_failed" / "ina219" / "ir.json").is_file()
    assert not (tmp_path / "generated_crates" / "ina219").exists()
    assert '"ina219"' not in (tmp_path / "generated_crates" / "Cargo.toml").read_text()
