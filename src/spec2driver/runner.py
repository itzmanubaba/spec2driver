"""Pipeline orchestration shared by the presentation tier (`cli`, `webui`): manifest selection, dependency wiring
and one awaitable run with a plain event callback. No terminal or HTTP concerns live here."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from spec2driver.models import TriageResult, VerifyReport

DEMO_DIR = "demo_output"
DEFAULT_MANIFEST = Path("datasheets/manifest.json")


class ManifestError(ValueError):
    """The chip manifest is missing, malformed or has no chips."""


def chip_cost_fn(db_path: Path, since_utc: str | None = None) -> Callable[[str], float]:
    """Per-chip finalized spend for THIS run (calls at/after `since_utc`), read-only query on the ledger DB."""
    from spec2driver.ledger import utc_now_iso

    since = since_utc or utc_now_iso()

    def chip_cost(chip_id: str) -> float:
        if not db_path.is_file():
            return 0.0
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM calls WHERE chip_id = ? AND timestamp_utc >= ?",
                (chip_id, since),
            ).fetchone()
        except sqlite3.Error:
            return 0.0
        finally:
            conn.close()
        return float(row[0] if row else 0.0)

    return chip_cost


@dataclass
class ManifestSelection:
    jobs: list[Any] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)


def resolve_manifest(root: Path, manifest: Path) -> Path:
    return manifest if manifest.is_absolute() else root / manifest


def load_manifest(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ManifestError(f"manifest not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ManifestError(f"manifest {path} is not valid JSON: {exc}") from exc
    chips = data.get("chips") if isinstance(data, dict) else data
    if not isinstance(chips, list):
        raise ManifestError(f"manifest {path} has no 'chips' list")
    return [c for c in chips if isinstance(c, dict) and c.get("chip_id")]


def entry_pdf_path(root: Path, entry: dict[str, Any]) -> Path:
    for key in ("pdf_path", "pdf", "local_path", "path"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            p = Path(value)
            if p.is_absolute():
                return p
            for base in (root, root / "datasheets"):
                if (base / p).is_file():
                    return base / p
            return root / p
    return root / "datasheets" / "pdfs" / f"{entry['chip_id']}.pdf"


def select_chips(
    root: Path, entries: list[dict[str, Any]], *, chips: list[str] | None = None, demo: bool = False
) -> ManifestSelection:
    from spec2driver.pipeline import ChipJob

    sel = ManifestSelection()
    wanted = set(chips) if chips else None
    known = {str(e["chip_id"]) for e in entries}
    if wanted:
        for missing in sorted(wanted - known):
            sel.skipped.append((missing, "not in manifest"))
    for entry in entries:
        chip_id = str(entry["chip_id"])
        if wanted is not None and chip_id not in wanted:
            continue
        if demo and entry.get("demo") is not True:
            continue
        sel.entries[chip_id] = entry
        status = entry.get("status")
        if status != "ok":
            sel.skipped.append((chip_id, f"manifest status={status!r} (need 'ok')"))
            continue
        pdf = entry_pdf_path(root, entry)
        if not pdf.is_file():
            sel.skipped.append((chip_id, f"pdf missing: {pdf}"))
            continue
        sel.jobs.append(ChipJob(
            chip_id=chip_id,
            part_number=str(entry.get("part_number") or chip_id.upper()),
            vendor=str(entry.get("vendor") or "unknown"),
            protocol=str(entry.get("protocol") or "i2c"),
            pdf_path=pdf,
        ))
    return sel


def gate1b_members(crates_dir: Path, work_dir: Path) -> set[str]:
    """Chips already in `crates_dir` whose checkpointed verify report passed (Gate 1b at minimum)."""
    members: set[str] = set()
    if not crates_dir.is_dir():
        return members
    for d in crates_dir.iterdir():
        if not (d.is_dir() and (d / "Cargo.toml").is_file() and (d / "ir.json").is_file()):
            continue
        try:
            rep = VerifyReport.model_validate_json((work_dir / d.name / "verify_report.json").read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if rep.all_passed and rep.gate1b_pass:
            members.add(d.name)
    return members


def cargo_target_for(settings: Any, crates_dir: Path) -> Path:
    """Separate Cargo target dir per crate tree. Demo and production crates share package names
    (`spec2driver-<chip>`); sharing one target dir lets cargo reuse a stale same-named binary."""
    if Path(crates_dir).resolve() == Path(settings.generated_crates_dir).resolve():
        return Path(settings.cargo_target_dir)
    return Path(crates_dir).parent / "cargo_target"


def build_deps(
    settings: Any,
    client: Any,
    ledger: Any,
    *,
    work_dir: Path,
    crates_dir: Path,
    failed_dir: Path,
    force: bool,
    fault_chips: frozenset[str] = frozenset(),
) -> Any:
    """Wire the real Wave 2-4 modules into `PipelineDeps` (imports are lazy)."""
    from spec2driver import codegen, extract, pdf_tools, triage, verifier
    from spec2driver.pipeline import ChipJob, PipelineDeps, make_heal_dep

    mode = settings.ingest_mode
    target_dir = cargo_target_for(settings, crates_dir)

    async def triage_dep(job: ChipJob) -> TriageResult:
        return await triage.triage_chip(
            client, chip_id=job.chip_id, part_number=job.part_number, vendor=job.vendor,
            pdf_path=job.pdf_path, work_dir=work_dir, mode=mode, force=force,
        )

    async def extract_dep(job: ChipJob, tri: TriageResult) -> Any:
        return await extract.extract_chip(
            client, chip_id=job.chip_id, part_number=job.part_number, vendor=job.vendor,
            expected_protocol=job.protocol, pdf_path=job.pdf_path, triage=tri, work_dir=work_dir,
            mode=mode, force=force,
        )

    async def verify_dep(chip_id: str, ir: Any, crate_dir: Path) -> VerifyReport:
        return await verifier.averify_chip(chip_id, ir, crate_dir, cargo_target_dir=target_dir)

    async def page_count_dep(job: ChipJob) -> int:
        info = await asyncio.to_thread(pdf_tools.get_pdf_info, job.pdf_path)
        return int(info.page_count)

    heal_plain = make_heal_dep(client, ledger)
    heal_fault = make_heal_dep(client, ledger, inject_demo_fault=True) if fault_chips else heal_plain

    async def heal_dep(job: ChipJob, *args: Any) -> Any:
        fn = heal_fault if job.chip_id in fault_chips else heal_plain
        return await fn(job, *args)

    def write_workspace(ws_dir: Path, members: list[str]) -> None:
        merged = sorted(set(members) | gate1b_members(ws_dir, work_dir))
        codegen.write_workspace(ws_dir, merged)

    return PipelineDeps(
        triage=triage_dep,
        extract=extract_dep,
        verify=verify_dep,
        heal=heal_dep,
        page_count=page_count_dep,
        work_dir=work_dir,
        crates_dir=crates_dir,
        failed_dir=failed_dir,
        write_workspace=write_workspace,
        chip_cost=chip_cost_fn(settings.ledger_db),
    )


@dataclass(frozen=True)
class RunPaths:
    work_dir: Path
    crates_dir: Path
    failed_dir: Path


def workspace_paths(root: Path, workspace_dir: Path | None = None) -> RunPaths:
    base = Path(workspace_dir) if workspace_dir is not None else Path(root) / DEMO_DIR
    return RunPaths(base / "work", base / "generated_crates", base / "generated_crates_failed")


def run_paths(settings: Any, root: Path, *, demo: bool) -> RunPaths:
    if demo:
        return workspace_paths(root)
    return RunPaths(Path(settings.work_dir), Path(settings.generated_crates_dir), Path(settings.failed_crates_dir))


@dataclass
class RunResult:
    outcomes: list[Any]
    summary: dict[str, Any]


async def run_jobs(
    settings: Any,
    jobs: list[Any],
    *,
    paths: RunPaths,
    concurrency: int,
    force: bool,
    fault_chips: frozenset[str],
    on_event: Callable[[Any, dict[str, Any]], None],
    before_pipeline: Callable[[Any], Any] | None = None,
) -> RunResult:
    """Run the live pipeline through `EmberClient` -> `BudgetLedger`. `on_event(event, ledger_summary)` fires on
    every per-chip stage transition with the ledger summary read right after it."""
    from spec2driver import ember_client
    from spec2driver.ledger import BudgetLedger
    from spec2driver.pipeline import run_pipeline

    ledger = BudgetLedger(settings.ledger_db, settings.trace_jsonl, settings.hard_cap_usd)
    async with ember_client.EmberClient(settings, ledger) as client:
        if before_pipeline is not None:
            await before_pipeline(client)
        deps = build_deps(settings, client, ledger, work_dir=paths.work_dir, crates_dir=paths.crates_dir,
                          failed_dir=paths.failed_dir, force=force, fault_chips=fault_chips)

        def forward(event: Any) -> None:
            try:
                summary = ledger.summary()
            except sqlite3.Error:
                summary = {}
            on_event(event, summary)

        outcomes = await run_pipeline(jobs, deps=deps, concurrency=concurrency, force=force,
                                      on_event=forward, demo_fault_chips=fault_chips)
    return RunResult(outcomes=outcomes, summary=ledger.summary())


async def run_demo(
    settings: Any,
    root: Path,
    *,
    inject_fault: bool,
    on_event: Callable[[Any, dict[str, Any]], None],
    concurrency: int = 12,
    force: bool = False,
    manifest: Path = DEFAULT_MANIFEST,
) -> RunResult:
    """`spec2driver run --demo`: the demo chips into demo_output/, recorded as a demo window so per-chip production
    costs never double-count it."""
    from spec2driver.benchmark import record_demo_window
    from spec2driver.ledger import utc_now_iso

    sel = select_chips(root, load_manifest(resolve_manifest(root, manifest)), demo=True)
    if not sel.jobs:
        raise ManifestError("no runnable demo chips in the manifest")
    fault_chips = frozenset({sel.jobs[0].chip_id}) if inject_fault else frozenset()
    note = "spec2driver run --demo" + (" --inject-demo-fault" if inject_fault else "")
    started = utc_now_iso()
    try:
        return await run_jobs(settings, sel.jobs, paths=run_paths(settings, root, demo=True),
                              concurrency=concurrency, force=force, fault_chips=fault_chips, on_event=on_event)
    finally:
        record_demo_window(root, started, utc_now_iso(), note)


async def run_custom_chip(
    settings: Any,
    root: Path,
    *,
    job: Any,
    inject_fault: bool = False,
    on_event: Callable[[Any, dict[str, Any]], None],
    workspace_dir: Path | None = None,
    force: bool = True,
) -> RunResult:
    """Compile a single customer datasheet job into the workbench workspace and record a demo window."""
    from spec2driver.benchmark import record_demo_window
    from spec2driver.ledger import utc_now_iso

    paths = workspace_paths(root, workspace_dir)
    fault_chips = frozenset({job.chip_id}) if inject_fault else frozenset()
    note = f"workbench compile {job.chip_id}" + (" --inject-demo-fault" if inject_fault else "")
    started = utc_now_iso()
    try:
        return await run_jobs(
            settings,
            [job],
            paths=paths,
            concurrency=1,
            force=force,
            fault_chips=fault_chips,
            on_event=on_event,
        )
    finally:
        record_demo_window(root, started, utc_now_iso(), note)
