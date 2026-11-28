"""`spec2driver` command-line interface (spec 07 §1): Typer commands + Rich output.

Every command resolves paths from a configurable repo root (hidden global `--root`, else the
`SPEC2DRIVER_ROOT` env var, else `config.REPO_ROOT`) so tests can run against tmp dirs.

Wave 2/3 modules (pdf_tools, prompts, triage, extract, codegen, verifier, ...) are imported lazily
inside the commands that need them, so offline commands (`budget`, `bench`, `verify`,
`demo-reset`, `--help`) work without them.

All Meta Model API traffic goes through `EmberClient` + `BudgetLedger`; this module never talks to
the API directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from spec2driver import config
from spec2driver.config import DISQUALIFICATION_LIMIT_USD, LONG_CONTEXT_THRESHOLD, MAX_OUTPUT_TOKENS
from spec2driver.models import TraceRecord, TriageResult, VerifyReport

app = typer.Typer(
    name="spec2driver",
    help="Compile semiconductor PDF datasheets into verified no_std Rust drivers with muse-ember-1.0.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
err_console = Console(stderr=True)

DEMO_DIR = "demo_output"
DEFAULT_MANIFEST = Path("datasheets/manifest.json")
DEFAULT_WORKSPACE = Path("generated_crates")
BUDGET_STAGES = ("smoke", "triage", "extract", "repair", "ablation_baseline")

# BME280 modality-probe expectations (spec 02 §2): register name -> address.
BME280_PROBE_REGISTERS = {"id": 0xD0, "reset": 0xE0, "ctrl_hum": 0xF2, "status": 0xF3, "ctrl_meas": 0xF4,
                          "config": 0xF5}
PROBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["registers"],
    "properties": {
        "registers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "address", "reset_value"],
                "properties": {
                    "name": {"type": "string"},
                    "address": {"type": "string"},
                    "reset_value": {"type": ["string", "null"]},
                },
            },
        }
    },
}
PROBE_PREFIX = (
    "You are a semiconductor datasheet register-map extractor. From the attached datasheet pages, list "
    "every register you can see with its name, hex address (e.g. \"0xD0\") and hex reset value (or null). "
    "Respond with JSON matching the provided schema only."
)


# --------------------------------------------------------------------------- root / settings


@dataclass
class CliState:
    root: Path


def _default_root() -> Path:
    env = os.environ.get("SPEC2DRIVER_ROOT")
    return Path(env) if env else config.REPO_ROOT


@app.callback()
def _main(
    ctx: typer.Context,
    root: Annotated[Path | None, typer.Option("--root", hidden=True, help="Repo root override (tests).")] = None,
) -> None:
    ctx.obj = CliState(root=(root or _default_root()).resolve())


def _root(ctx: typer.Context) -> Path:
    state = ctx.obj if isinstance(ctx.obj, CliState) else None
    return state.root if state is not None else _default_root().resolve()


def _fail(message: str, code: int = 1) -> typer.Exit:
    err_console.print(f"[bold red]error:[/bold red] {message}")
    return typer.Exit(code)


def _load_settings_or_exit(root: Path) -> Any:
    try:
        return config.load_settings(root)
    except ValueError as exc:
        raise _fail(str(exc)) from exc


def _require_api_key(settings: Any) -> None:
    if not settings.has_api_key:
        raise _fail(
            "MODEL_API_KEY (or MUSE_API_KEY) is not set in the environment or <repo>/.env — refusing to start a "
            "live run. Offline commands (verify, bench, budget, demo-reset) do not need a key.",
            code=2,
        )


# --------------------------------------------------------------------------- trace helpers


def load_trace_records(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Validated trace records (as dicts) + error messages for invalid lines. Missing file -> empty."""
    records: list[dict[str, Any]] = []
    errors: list[str] = []
    if not path.is_file():
        return records, errors
    with path.open("r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                records.append(TraceRecord.model_validate(json.loads(line)).model_dump())
            except (json.JSONDecodeError, ValidationError) as exc:
                errors.append(f"line {lineno}: {type(exc).__name__}: {str(exc).splitlines()[0]}")
    return records, errors


def _chip_cost_fn(db_path: Path, since_utc: str | None = None) -> Callable[[str], float]:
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


# --------------------------------------------------------------------------- manifest


@dataclass
class ManifestSelection:
    jobs: list[Any] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)


def _resolve_manifest(root: Path, manifest: Path) -> Path:
    return manifest if manifest.is_absolute() else root / manifest


def _load_manifest(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise _fail(f"manifest not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise _fail(f"manifest {path} is not valid JSON: {exc}") from exc
    chips = data.get("chips") if isinstance(data, dict) else data
    if not isinstance(chips, list):
        raise _fail(f"manifest {path} has no 'chips' list")
    return [c for c in chips if isinstance(c, dict) and c.get("chip_id")]


def _entry_pdf_path(root: Path, entry: dict[str, Any]) -> Path:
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
        pdf = _entry_pdf_path(root, entry)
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


# --------------------------------------------------------------------------- production deps


def _gate1b_members(crates_dir: Path, work_dir: Path) -> set[str]:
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
        # Merge with previously-passing crates so a partial run (--chips / smoke) never drops members.
        merged = sorted(set(members) | _gate1b_members(ws_dir, work_dir))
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
        chip_cost=_chip_cost_fn(settings.ledger_db),
    )


async def _run_jobs_live(
    settings: Any,
    jobs: list[Any],
    *,
    work_dir: Path,
    crates_dir: Path,
    failed_dir: Path,
    concurrency: int,
    force: bool,
    fault_chips: frozenset[str],
    title: str,
    probe: Callable[[Any], Any] | None = None,
) -> tuple[list[Any], Any, dict[str, Any]]:
    from rich.live import Live

    from spec2driver.dashboard import Dashboard
    from spec2driver.ember_client import EmberClient
    from spec2driver.ledger import BudgetLedger
    from spec2driver.pipeline import PipelineEvent, run_pipeline

    ledger = BudgetLedger(settings.ledger_db, settings.trace_jsonl, settings.hard_cap_usd)
    dash = Dashboard(title=title, model=settings.model, hard_cap_usd=settings.hard_cap_usd)
    dash.set_spend(ledger.summary())
    async with EmberClient(settings, ledger) as client:
        if probe is not None:
            await probe(client)
        deps = build_deps(settings, client, ledger, work_dir=work_dir, crates_dir=crates_dir,
                          failed_dir=failed_dir, force=force, fault_chips=fault_chips)
        with Live(dash, console=console, refresh_per_second=8, transient=False) as live:

            def on_event(ev: PipelineEvent) -> None:
                dash.update(ev)
                with contextlib.suppress(sqlite3.Error):
                    dash.set_spend(ledger.summary())
                live.refresh()

            outcomes = await run_pipeline(jobs, deps=deps, concurrency=concurrency, force=force,
                                          on_event=on_event, demo_fault_chips=fault_chips)
            dash.set_spend(ledger.summary())
            dash.finish()
            live.refresh()
    return outcomes, dash, ledger.summary()


def _print_outcomes(outcomes: list[Any]) -> int:
    failed = [o for o in outcomes if not o.passed]
    for o in failed:
        err_console.print(f"[red]✗ {o.chip_id}[/red]: {o.error or 'gates failed'}")
    healed = sum(1 for o in outcomes if o.passed and o.healed)
    console.print(f"[bold]{len(outcomes) - len(failed)}[/bold] passed ({healed} healed), "
                  f"[bold]{len(failed)}[/bold] failed")
    return 1 if failed else 0


def _print_spend(summary: dict[str, Any]) -> None:
    from spec2driver.dashboard import tokens_saved_usd

    console.print(
        f"spend ${summary['total_cost_usd']:.4f} / cap ${summary['hard_cap_usd']:.2f} · "
        f"calls {summary['calls']} · cache hit {summary['cache_hit_pct']:.1f}% · "
        f"cached {summary['cached_tokens']:,} tok (saved ${tokens_saved_usd(summary['cached_tokens']):.4f}) · "
        f"calls >200K: {summary['calls_over_200k']}"
    )


# --------------------------------------------------------------------------- smoke


def _probe_pages(pdf_path: Path, n: int = 4) -> list[int]:
    """Pick the BME280 register-map slice locally (zero tokens) by scoring page text for register names."""
    import fitz  # pymupdf

    needles = [*BME280_PROBE_REGISTERS, "0xd0", "0xe0", "0xf2", "0xf3", "0xf4", "0xf5", "memory map"]
    with fitz.open(pdf_path) as doc:
        scores = []
        for i in range(doc.page_count):
            text = doc[i].get_text().lower()
            scores.append(sum(text.count(k) for k in needles))
        count = doc.page_count
    if not scores:
        return []
    best = max(range(count), key=lambda i: (scores[i], -i))
    start = max(0, min(best, count - n))
    return list(range(start + 1, min(count, start + n) + 1))


def _make_probe(chip_id: str, pdf_path: Path, results: list[dict[str, Any]]) -> Callable[[Any], Any]:
    async def probe(client: Any) -> None:
        from spec2driver import pdf_tools
        from spec2driver.ember_client import EmberAPIError

        pages = _probe_pages(pdf_path)
        for mode in ("pdf", "png"):
            row: dict[str, Any] = {"mode": mode, "pages": pages}
            blocks = pdf_tools.build_page_media_blocks(pdf_path, pages, mode, 150)
            msgs = [
                {"role": "developer", "content": [{"type": "input_text", "text": PROBE_PREFIX}]},
                {"role": "user", "content": [{"type": "input_text", "text": f"chip_id={chip_id} pages={pages}"},
                                             *blocks]},
            ]
            try:
                resp = await client.create_response(
                    chip_id=chip_id, stage="smoke", effort="low", input=msgs, schema_name="probe_registers",
                    json_schema=PROBE_SCHEMA, max_output_tokens=MAX_OUTPUT_TOKENS["smoke"], pages=pages,
                    ingest_mode=mode,
                )
            except EmberAPIError as exc:
                row.update(accepted=False, error=str(exc)[:200])
                results.append(row)
                continue
            found: set[int] = set()
            for reg in (resp.parsed or {}).get("registers", []):
                try:
                    found.add(int(str(reg.get("address", "")), 16))
                except ValueError:
                    continue
            expected = set(BME280_PROBE_REGISTERS.values())
            row.update(accepted=True, input_tokens=resp.preflight_input_tokens,
                       tokens_per_page=resp.preflight_input_tokens / max(1, len(pages)),
                       matched=len(found & expected), expected=len(expected), cost_usd=resp.cost_usd)
            results.append(row)

    return probe


def _print_probe(results: list[dict[str, Any]]) -> None:
    table = Table(title="Modality probe (spec 02 §2)")
    for col in ("Mode", "Pages", "Accepted", "Input tokens", "Tokens/page", "BME280 regs", "Cost ($)"):
        table.add_column(col)
    for r in results:
        ok = r.get("accepted")
        table.add_row(
            r["mode"], ",".join(map(str, r["pages"])), "✓" if ok else f"✗ {r.get('error', '')}",
            f"{r.get('input_tokens', 0):,}" if ok else "-", f"{r.get('tokens_per_page', 0):,.0f}" if ok else "-",
            f"{r.get('matched', 0)}/{r.get('expected', 0)}" if ok else "-", f"{r.get('cost_usd', 0.0):.4f}",
        )
    console.print(table)
    accepted = [r for r in results if r.get("accepted")]
    if accepted:
        best = max(accepted, key=lambda r: (r["matched"], -r["input_tokens"]))
        console.print(f"suggested: set [bold]SPEC2DRIVER_INGEST_MODE={best['mode']}[/bold] in .env")


@app.command()
def smoke(
    ctx: typer.Context,
    chip: str = typer.Option("bme280", "--chip", help="Manifest chip_id to run end-to-end."),
    probe_modalities: bool = typer.Option(False, "--probe-modalities", help="Run the PDF vs PNG ingest probe first."),
    manifest: Annotated[Path, typer.Option("--manifest")] = DEFAULT_MANIFEST,
    force: bool = typer.Option(False, "--force", help="Ignore checkpoints and re-pay API stages."),
) -> None:
    """Live smoke test: one chip through Triage -> Extract -> Codegen -> Gate 1 & 2 (needs API key)."""
    root = _root(ctx)
    settings = _load_settings_or_exit(root)
    _require_api_key(settings)
    sel = select_chips(root, _load_manifest(_resolve_manifest(root, manifest)), chips=[chip])
    for chip_id, why in sel.skipped:
        err_console.print(f"[yellow]skipping {chip_id}[/yellow]: {why}")
    if not sel.jobs:
        raise _fail(f"chip {chip!r} is not runnable")
    job = sel.jobs[0]
    probe_results: list[dict[str, Any]] = []
    probe = _make_probe(job.chip_id, job.pdf_path, probe_results) if probe_modalities else None
    outcomes, _dash, summary = asyncio.run(_run_jobs_live(
        settings, sel.jobs, work_dir=settings.work_dir, crates_dir=settings.generated_crates_dir,
        failed_dir=settings.failed_crates_dir, concurrency=1, force=force, fault_chips=frozenset(),
        title=f"spec2driver smoke · {job.chip_id}", probe=probe,
    ))
    if probe_results:
        _print_probe(probe_results)
    _print_spend(summary)
    raise typer.Exit(_print_outcomes(outcomes))


# --------------------------------------------------------------------------- run


@app.command()
def run(
    ctx: typer.Context,
    manifest: Annotated[Path, typer.Option("--manifest")] = DEFAULT_MANIFEST,
    concurrency: int | None = typer.Option(None, "--concurrency", min=1, max=12,
                                           help="API fan-out (1..12; default 6, or 12 with --demo)."),
    chips: str | None = typer.Option(None, "--chips", help="Comma-separated chip_ids (default: all)."),
    demo: bool = typer.Option(False, "--demo", help="Demo chips only, written under demo_output/."),
    force: bool = typer.Option(False, "--force", help="Ignore checkpoints and re-pay API stages."),
    inject_demo_fault: bool = typer.Option(False, "--inject-demo-fault",
                                           help="Inject a labelled fault into the first chip to show self-healing."),
) -> None:
    """Batch-compile manifest chips with a live Rich dashboard (needs API key)."""
    root = _root(ctx)
    settings = _load_settings_or_exit(root)
    _require_api_key(settings)
    if concurrency is None:
        concurrency = 12 if demo else 6
    chip_list = [c.strip() for c in chips.split(",") if c.strip()] if chips else None
    sel = select_chips(root, _load_manifest(_resolve_manifest(root, manifest)), chips=chip_list, demo=demo)
    for chip_id, why in sel.skipped:
        err_console.print(f"[yellow]skipping {chip_id}[/yellow]: {why}")
    if not sel.jobs:
        raise _fail("no runnable chips selected")
    if demo:
        base = root / DEMO_DIR
        work_dir, crates_dir, failed_dir = base / "work", base / "generated_crates", base / "generated_crates_failed"
    else:
        work_dir, crates_dir = settings.work_dir, settings.generated_crates_dir
        failed_dir = settings.failed_crates_dir
    fault_chips = frozenset({sel.jobs[0].chip_id}) if inject_demo_fault else frozenset()
    from spec2driver.benchmark import record_demo_window
    from spec2driver.ledger import utc_now_iso

    started = utc_now_iso()
    try:
        outcomes, _dash, summary = asyncio.run(_run_jobs_live(
            settings, sel.jobs, work_dir=work_dir, crates_dir=crates_dir, failed_dir=failed_dir,
            concurrency=concurrency, force=force, fault_chips=fault_chips,
            title="spec2driver run --demo" if demo else "spec2driver run",
        ))
    finally:
        if demo:
            record_demo_window(root, started, utc_now_iso(), "spec2driver run --demo"
                               + (" --inject-demo-fault" if inject_demo_fault else ""))
    _print_spend(summary)
    raise typer.Exit(_print_outcomes(outcomes))


# --------------------------------------------------------------------------- verify


@dataclass
class CrateTestResult:
    name: str
    passed_tests: int = 0
    failed_tests: int = 0
    ran: bool = False
    failed: bool = False
    compile_error: bool = False
    failed_targets: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.compile_error:
            return "COMPILE ERROR"
        if self.failed or self.failed_tests:
            return "FAIL"
        return "PASS" if self.ran else "NOT RUN"


def _norm(name: str) -> str:
    return name.replace("-", "_")


_RE_UNITTESTS = re.compile(r"^\s*Running unittests \S+ \((?:.*[/\\])?([A-Za-z0-9_]+)-[0-9a-f]+(?:\.exe)?\)")
_RE_RUNNING = re.compile(r"^\s*Running (\S+) \(")
_RE_DOCTESTS = re.compile(r"^\s*Doc-tests (\S+)")
_RE_RESULT = re.compile(r"test result: (\w+)\. (\d+) passed; (\d+) failed")
_RE_RERUN = re.compile(r"-p ([A-Za-z0-9_\-]+)((?: --[a-z]+(?: [A-Za-z0-9_\-]+)?)*)")
_RE_NOCOMPILE = re.compile(r"error: could not compile `([^`]+)`")


def parse_cargo_test_output(text: str, members: list[str]) -> dict[str, CrateTestResult]:
    """Attribute `cargo test --workspace` results to crates.

    Cargo runs each package's targets contiguously (lib unittests first, then integration tests,
    doc-tests at the end), so a target belongs to the most recent `unittests` crate; explicit
    `-p <crate>` rerun hints and `could not compile` lines mark failures unambiguously.
    """
    results: dict[str, CrateTestResult] = {_norm(m): CrateTestResult(_norm(m)) for m in members}

    def get(name: str) -> CrateTestResult:
        key = _norm(name)
        if key not in results:
            results[key] = CrateTestResult(key)
        return results[key]

    current: str | None = None
    target = ""
    for line in text.splitlines():
        if m := _RE_UNITTESTS.match(line):
            current, target = m.group(1), "lib"
            continue
        if m := _RE_DOCTESTS.match(line):
            current, target = m.group(1), "doc"
            continue
        if m := _RE_RUNNING.match(line):
            target = m.group(1)
            continue
        if (m := _RE_RESULT.search(line)) and current is not None:
            r = get(current)
            r.ran = True
            r.passed_tests += int(m.group(2))
            r.failed_tests += int(m.group(3))
            if m.group(1) != "ok":
                r.failed = True
                if target and target not in r.failed_targets:
                    r.failed_targets.append(target)
            continue
        if m := _RE_NOCOMPILE.search(line):
            r = get(m.group(1).split()[0])
            r.compile_error = r.failed = True
            continue
        if "error: test failed" in line or line.strip().startswith("`-p "):
            for m in _RE_RERUN.finditer(line):
                r = get(m.group(1))
                r.failed = True
                tgt = m.group(2).strip()
                if tgt.startswith("--test "):
                    tgt = f"tests/{tgt.split()[1]}.rs"
                elif tgt == "--lib":
                    tgt = "lib"
                if tgt and tgt not in r.failed_targets:
                    r.failed_targets.append(tgt)
    return results



def _workspace_members(ws_dir: Path) -> list[str]:
    try:
        data = tomllib.loads((ws_dir / "Cargo.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    members = data.get("workspace", {}).get("members", [])
    names: list[str] = []
    for m in members:
        if not isinstance(m, str):
            continue
        pkg = ws_dir / m / "Cargo.toml"
        try:
            names.append(str(tomllib.loads(pkg.read_text(encoding="utf-8"))["package"]["name"]))
        except (OSError, KeyError, tomllib.TOMLDecodeError):
            names.append(Path(m).name)
    return names


@app.command()
def verify(
    ctx: typer.Context,
    workspace: Annotated[Path, typer.Option("--workspace", help="Cargo workspace directory.")] = DEFAULT_WORKSPACE,
) -> None:
    """Run `cargo test --workspace` offline and print a per-crate pass/fail table."""
    root = _root(ctx)
    ws = workspace if workspace.is_absolute() else root / workspace
    manifest = ws / "Cargo.toml"
    if not manifest.is_file():
        raise _fail(f"no workspace Cargo.toml at {manifest}")
    members = _workspace_members(ws)
    env = dict(os.environ)
    settings = _load_settings_or_exit(root)
    env["CARGO_TARGET_DIR"] = str(cargo_target_for(settings, ws))
    cmd = ["cargo", "test", "--workspace", "--no-fail-fast", "--manifest-path", str(manifest)]
    console.print(f"[dim]$ {' '.join(cmd)}[/dim]")
    try:
        # Merge stderr into stdout: cargo prints "Running <target>" on stderr and results on stdout.
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
                              check=False)
    except FileNotFoundError as exc:
        raise _fail("cargo not found on PATH") from exc
    output = proc.stdout or ""
    results = parse_cargo_test_output(output, members)

    table = Table(title=f"cargo test --workspace · {ws}")
    for col, justify in (("Crate", "left"), ("Status", "center"), ("Passed", "right"), ("Failed", "right"),
                         ("Failing targets", "left")):
        table.add_column(col, justify=justify)  # type: ignore[arg-type]
    style = {"PASS": "bold green", "FAIL": "bold red", "COMPILE ERROR": "bold red", "NOT RUN": "yellow"}
    for name in sorted(results):
        r = results[name]
        table.add_row(name, f"[{style[r.status]}]{r.status}[/]", str(r.passed_tests), str(r.failed_tests),
                      ", ".join(r.failed_targets) or "-")
    console.print(table)
    n_pass = sum(1 for r in results.values() if r.status == "PASS")
    console.print(f"[bold]{n_pass}/{len(results)}[/bold] crates passed · "
                  f"{sum(r.passed_tests for r in results.values())} tests passed, "
                  f"{sum(r.failed_tests for r in results.values())} failed · cargo exit {proc.returncode}")
    if proc.returncode != 0:
        tail = "\n".join(output.strip().splitlines()[-15:])
        err_console.print(f"[dim]{tail}[/dim]")
    raise typer.Exit(0 if proc.returncode == 0 else 1)


# --------------------------------------------------------------------------- bench


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def build_corpus_summary(root: Path) -> dict[str, Any]:
    """Corpus stats computed from real artifacts: work/*/triage.json, work/*/verify_report.json, manifest."""
    work = root / "work"
    triages: dict[str, TriageResult] = {}
    reports: dict[str, VerifyReport] = {}
    if work.is_dir():
        for p in sorted(work.glob("*/triage.json")):
            try:
                triages[p.parent.name] = TriageResult.model_validate_json(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
        for p in sorted(work.glob("*/verify_report.json")):
            try:
                reports[p.parent.name] = VerifyReport.model_validate_json(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
    manifest_pages: dict[str, int] = {}
    data = _read_json(root / "datasheets" / "manifest.json")
    chips = data.get("chips") if isinstance(data, dict) else data
    for entry in chips if isinstance(chips, list) else []:
        if not isinstance(entry, dict) or not entry.get("chip_id"):
            continue
        for key in ("page_count", "pages"):
            if isinstance(entry.get(key), int) and not isinstance(entry.get(key), bool):
                manifest_pages[str(entry["chip_id"])] = int(entry[key])
                break

    processed = sorted(set(triages) | set(reports))
    total_pages = kept = 0
    for chip in processed:
        tri = triages.get(chip)
        if tri is not None:
            total_pages += tri.page_count or manifest_pages.get(chip, 0)
            kept += len(tri.kept_pages)
        else:
            total_pages += manifest_pages.get(chip, 0)
    failed = {c for c, r in reports.items() if not r.all_passed}
    failed_dir = root / "generated_crates_failed"
    if failed_dir.is_dir():
        failed |= {d.name for d in failed_dir.iterdir() if d.is_dir()}
    return {
        "total_chips": len(processed),
        "total_pdf_pages": total_pages,
        "kept_pages_after_triage": kept,
        "pages_dropped_pct": round(100.0 * (1 - kept / total_pages), 2) if total_pages else 0.0,
        "gate1a_pass_count": sum(1 for r in reports.values() if r.gate1a_pass),
        "gate1b_pass_count": sum(1 for r in reports.values() if r.gate1b_pass),
        "gate2_pass_count": sum(1 for r in reports.values() if r.gate2_pass),
        "healed_chips_count": sum(1 for r in reports.values() if r.all_passed and r.healed_on_attempt is not None),
        "failed_chips": sorted(failed),
    }


@app.command()
def bench(ctx: typer.Context) -> None:
    """Gate 3: score generated_crates/<chip>/ir.json against ground_truth/*.json; write benchmark_report.json."""
    from spec2driver import benchmark
    from spec2driver.models import Ablation, BenchmarkReport

    root = _root(ctx)
    settings = _load_settings_or_exit(root)
    gt_dir = root / "ground_truth"
    if not gt_dir.is_dir() or not any(gt_dir.glob("*.json")):
        raise _fail(f"no ground truth files in {gt_dir}")
    crates = root / "generated_crates"
    preds = {d.name: d / "ir.json" for d in crates.iterdir() if (d / "ir.json").is_file()} if crates.is_dir() else {}
    try:
        scores = benchmark.score_directory(preds, gt_dir)
        records = benchmark.read_trace(settings.trace_jsonl)
    except (ValidationError, ValueError) as exc:
        raise _fail(f"invalid artifact: {str(exc).splitlines()[0]}") from exc
    macro = benchmark.macro_average(scores)

    out_path = settings.traces_dir / "benchmark_report.json"
    ablation = None
    existing = _read_json(out_path)
    if isinstance(existing, dict) and existing.get("ablation"):
        try:
            ablation = Ablation.model_validate(existing["ablation"])
        except ValidationError:
            err_console.print("[yellow]warning:[/yellow] existing ablation block is invalid; dropping it")

    report = BenchmarkReport.model_validate({
        "generated_at_utc": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "corpus_summary": build_corpus_summary(root),
        "gate3_ground_truth": {"macro_avg": macro.model_dump(), "per_chip": [s.score.model_dump() for s in scores]},
        "ablation": ablation.model_dump() if ablation is not None else None,
        "spend_summary": benchmark.spend_summary(records, settings.hard_cap_usd).model_dump(),
    })
    benchmark.dump_json(out_path, report.model_dump(mode="json"))

    table = Table(title="Gate 3 — ground-truth differential benchmark")
    cols = ("Chip", "GT", "Pred", "Matched", "Reg P", "Reg R", "Reg F1", "Reset acc", "Access acc", "Bitfield F1")
    for col in cols:
        table.add_column(col, justify="left" if col == "Chip" else "right")
    for s in scores:
        c = s.score
        table.add_row(c.chip_id, str(c.gt_registers), str(c.pred_registers), str(c.matched_registers),
                      f"{c.register_precision:.3f}", f"{c.register_recall:.3f}", f"{c.register_f1:.3f}",
                      f"{c.reset_value_accuracy:.3f}", f"{c.access_mode_accuracy:.3f}", f"{c.bitfield_span_f1:.3f}")
    table.add_section()
    table.add_row("[bold]macro avg[/bold]", "", "", "", f"{macro.register_precision:.3f}",
                  f"{macro.register_recall:.3f}", f"{macro.register_f1:.3f}", f"{macro.reset_value_accuracy:.3f}",
                  f"{macro.access_mode_accuracy:.3f}", f"{macro.bitfield_span_f1:.3f}")
    console.print(table)
    console.print(f"wrote {out_path}")


# --------------------------------------------------------------------------- ablation


ABLATION_CHIPS = "bme280,ina219,ads1115,mpu6050,mcp23017"


@app.command()
def ablation(
    ctx: typer.Context,
    chips: Annotated[str, typer.Option("--chips", help="Comma-separated chip ids (spec 06: 5 chips).")] = ABLATION_CHIPS,
    manifest: Annotated[Path, typer.Option("--manifest")] = DEFAULT_MANIFEST,
    estimate_only: Annotated[bool, typer.Option("--estimate-only", help="Free pre-flight pricing only.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Ignore baseline checkpoints and re-pay.")] = False,
    concurrency: Annotated[int, typer.Option("--concurrency", min=1, max=12)] = 6,
) -> None:
    """Cascade vs All-xhigh/no-triage ablation: free estimate -> capped ($1.50) baseline run -> report."""
    import json as _json

    from spec2driver import ablation as abl
    from spec2driver.benchmark import read_trace
    from spec2driver.ember_client import EmberClient
    from spec2driver.ledger import BudgetLedger
    from spec2driver.models import BenchmarkReport

    root = _root(ctx)
    settings = _load_settings_or_exit(root)
    if not settings.has_api_key:
        raise _fail("MODEL_API_KEY is not set; ablation needs live calls", code=2)
    chip_list = [c.strip() for c in chips.split(",") if c.strip()]
    sel = select_chips(root, _load_manifest(_resolve_manifest(root, manifest)), chips=chip_list)
    for chip_id, why in sel.skipped:
        err_console.print(f"[yellow]skipping {chip_id}[/yellow]: {why}")
    if not sel.jobs:
        raise _fail("no runnable chips selected")

    async def _go() -> tuple[Any, Any]:
        ledger = BudgetLedger(settings.ledger_db, settings.trace_jsonl, settings.hard_cap_usd)
        async with EmberClient(settings, ledger) as client:
            est = await abl.estimate_baseline(client, sel.jobs, mode=settings.ingest_mode)
            if estimate_only:
                return est, None
            res = await abl.run_baseline(client, sel.jobs, work_dir=settings.work_dir, mode=settings.ingest_mode,
                                         ledger=ledger, force=force, concurrency=concurrency)
            return est, res

    try:
        est, res = asyncio.run(_go())
    except abl.AblationBudgetError as exc:
        raise _fail(str(exc), code=2) from exc
    console.print(f"baseline estimate: ${est.total_est_cost_usd:.4f} for {len(est.chips)} chips "
                  f"({est.total_input_tokens:,} input tokens; cap ${abl.config.ABLATION_BUDGET_CAP_USD:.2f})")
    if res is None:
        return
    for c in res.chips:
        console.print(f"  {c.chip_id:10} {c.status:18} chunks {c.chunks_done}/{c.chunks_total}  {c.wall_s:6.1f}s"
                      + (f"  {c.error}" if c.error else ""))
    abl_block, extras = abl.summarize_ablation(root=root, chips=[j.chip_id for j in sel.jobs],
                                               trace_records=read_trace(settings.trace_jsonl),
                                               ground_truth_dir=settings.ground_truth_dir)
    out_path = settings.traces_dir / "benchmark_report.json"
    if out_path.is_file():
        report = _json.loads(out_path.read_text(encoding="utf-8"))
        report["ablation"] = abl_block.model_dump()
        BenchmarkReport.model_validate(report)
        from spec2driver.benchmark import dump_json

        dump_json(out_path, report)
        dump_json(settings.traces_dir / "ablation_tokens.json", extras)
        console.print(f"updated {out_path}")
    else:
        err_console.print("[yellow]no benchmark_report.json yet; run `spec2driver bench` then re-run ablation "
                          "(baseline checkpoints are reused, no re-spend)[/yellow]")
    a = abl_block
    console.print(f"baseline ${a.baseline_cost_usd:.4f} vs cascade ${a.cascade_cost_usd:.4f} -> "
                  f"{a.cost_reduction_x:.2f}x cheaper; reg F1 {a.baseline_register_f1:.3f} vs "
                  f"{a.cascade_register_f1:.3f}; bitfield F1 {a.baseline_bitfield_f1:.3f} vs {a.cascade_bitfield_f1:.3f}")


# --------------------------------------------------------------------------- budget


@app.command()
def budget(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print the summary as JSON."),
) -> None:
    """Cumulative spend, remaining budget, by-stage breakdown and 200K-token audit from traces/trace.jsonl."""
    from spec2driver.ledger import summarize_records

    root = _root(ctx)
    settings = _load_settings_or_exit(root)
    trace = settings.trace_jsonl
    records, errors = load_trace_records(trace)
    s = summarize_records(records, settings.hard_cap_usd)
    total = float(s["total_cost_usd"])
    s["remaining_under_cap_usd"] = max(0.0, settings.hard_cap_usd - total)
    s["remaining_under_limit_usd"] = max(0.0, DISQUALIFICATION_LIMIT_USD - total)
    s["uncached_input_tokens"] = s["input_tokens"] - s["cached_tokens"]
    s["invalid_lines"] = len(errors)
    s["trace_path"] = str(trace)

    if as_json:
        typer.echo(json.dumps(s, indent=2))
    else:
        t = Table(title=f"Budget · {trace}{'' if trace.is_file() else ' (missing -> empty)'}", show_header=False)
        t.add_column("Metric", style="dim")
        t.add_column("Value", justify="right")
        t.add_row("Calls", f"{s['calls']} (ok {s['ok_calls']}, error {s['error_calls']})")
        t.add_row("Cumulative spend", f"${total:.4f}")
        t.add_row(f"Remaining under ${settings.hard_cap_usd:.2f} cap", f"${s['remaining_under_cap_usd']:.4f}")
        t.add_row(f"Remaining under ${DISQUALIFICATION_LIMIT_USD:.2f} limit", f"${s['remaining_under_limit_usd']:.4f}")
        t.add_row("Input tokens (total)", f"{s['input_tokens']:,}")
        t.add_row("  cached", f"{s['cached_tokens']:,}")
        t.add_row("  uncached", f"{s['uncached_input_tokens']:,}")
        t.add_row("Cache hit rate", f"{s['cache_hit_pct']:.2f}%")
        t.add_row("Output tokens", f"{s['output_tokens']:,}")
        t.add_row("Reasoning tokens", f"{s['reasoning_tokens']:,}")
        over = s["calls_over_200k"]
        t.add_row(f"Calls over {LONG_CONTEXT_THRESHOLD // 1000}K input tokens",
                  f"[bold {'green' if over == 0 else 'red'}]{over}[/]")
        console.print(t)
        st = Table(title="Spend by stage")
        st.add_column("Stage")
        st.add_column("Cost ($)", justify="right")
        by_stage = dict(s["by_stage"])
        for stage in sorted(set(BUDGET_STAGES) | set(by_stage), key=lambda x: (x not in BUDGET_STAGES, x)):
            st.add_row(stage, f"{by_stage.get(stage, 0.0):.6f}")
        console.print(st)

    status = 0
    for err in errors:
        err_console.print(f"[red]INVALID trace {err}[/red]")
        status = 1
    if total >= settings.hard_cap_usd:
        err_console.print(f"[bold red]FAIL:[/bold red] spend ${total:.6f} >= hard cap ${settings.hard_cap_usd:.2f}")
        status = 1
    if s["calls_over_200k"]:
        err_console.print(f"[bold red]FAIL:[/bold red] {s['calls_over_200k']} call(s) exceeded 200,000 input tokens")
        status = 1
    raise typer.Exit(status)


# --------------------------------------------------------------------------- demo-reset


def _load_demo_reset_module(root: Path) -> Any:
    candidates = [Path(__file__).resolve().parents[2] / "scripts" / "demo_reset.py",
                  root / "scripts" / "demo_reset.py"]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("spec2driver_demo_reset", path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules.setdefault("spec2driver_demo_reset", module)
            spec.loader.exec_module(module)
            return module
    raise _fail("scripts/demo_reset.py not found")


@app.command("demo-reset")
def demo_reset(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="List what would be deleted."),
) -> None:
    """Delete demo_output/ only (never generated_crates/, work/, traces/)."""
    root = _root(ctx)
    module = _load_demo_reset_module(root)
    paths = module.reset_demo(root, dry_run=dry_run)
    if not paths:
        console.print(f"nothing to delete ({root / DEMO_DIR} does not exist)")
    for p in paths:
        console.print(f"{'would delete' if dry_run else 'deleted'}: {p}")


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
