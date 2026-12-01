"""Cascade vs. All-``xhigh`` ablation (spec 06 §2) — the Baseline ``all_xhigh_no_triage`` arm.

Baseline settings (documented for the README / judges):

* **No triage.** Every page ``1..page_count`` of each datasheet is sent, in consecutive chunks of
  ``chunk_size`` (default 8) pages; each page lands in exactly one chunk. On ``ContextBudgetError`` (pre-flight
  count > 195K) a chunk is halved (8 -> 4 -> 2 -> 1), exactly like Stage 2.
* **Effort ``xhigh``** on every chunk, ``stage="ablation_baseline"``, ``max_output_tokens=32768``, same
  ``RegisterMapIR`` JSON schema, same extraction instructions and same deterministic normaliser/merger
  (``extract.merge_chunk_irs`` -> ``extract.normalize_chunk_ir``) as production.
* **No cross-chip cache reuse.** The developer prefix is salted per chip:
  ``f"[ablation run {chip_id}]\\n" + prompts.extraction_prefix_text()``. The salt is the very first bytes of the
  request, so no chip can reuse another chip's (or production's) cached prefix. Chunks of the SAME chip share an
  identical salted prefix, so intra-chip caching still happens and is reported honestly from ``trace.jsonl``.
* **Budget.** ``estimate_baseline`` uses only the free pre-flight count endpoint and prices input as fully
  uncached at $0.10/1M plus an assumed output allowance (default 6000 tokens/chunk incl. reasoning at
  $0.50/1M). ``run_baseline`` refuses to start when ``already-spent + estimate > cap_usd``
  (``config.ABLATION_BUDGET_CAP_USD`` = $1.50) and re-checks ``ledger.spent_by_stage()["ablation_baseline"]``
  before every chunk call, stopping and recording a partial result if the cap is reached. All calls still
  go through ``EmberClient`` + ``BudgetLedger`` (global $8.50 hard cap).

The Cascade arm is NOT re-run: ``summarize_ablation`` reuses the production artifacts and trace records.

Artifacts: ``work_dir/ablation_baseline/<chip_id>/ir_raw.json`` (atomic; its presence marks the chip done),
per-chunk payloads under ``.../chunks/`` (a partial run never re-pays finished chunks), ``status.json`` per chip,
and ``work_dir/ablation_baseline/timing.json`` (``{"chips": {chip: {"wall_s": ...}}, "total_wall_s": ...}``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from spec2driver import benchmark, config, extract, pdf_tools, prompts
from spec2driver.checkpoint import atomic_write_json, load_json, load_model, write_model
from spec2driver.ember_client import ContextBudgetError
from spec2driver.ledger import BudgetExceededError
from spec2driver.models import Ablation, RegisterMapIR, TraceRecord, load_schema
from spec2driver.pipeline import ChipJob
from spec2driver.triage import gather_all, response_payload, split_half

log = logging.getLogger(__name__)

STAGE = "ablation_baseline"
EFFORT = "xhigh"
SCHEMA_NAME = "RegisterMapIR"
CHUNK_SIZE = 8
MAX_OUTPUT_TOKENS = config.MAX_OUTPUT_TOKENS[STAGE]  # 32768
DEFAULT_EST_OUTPUT_TOKENS_PER_CHUNK = 6000
INPUT_USD_PER_M = 0.10
OUTPUT_USD_PER_M = 0.50
BASELINE_DIRNAME = "ablation_baseline"
CASCADE_STAGES = ("triage", "extract", "repair")


class AblationBudgetError(RuntimeError):
    """The baseline estimate does not fit under the ablation cap."""


# --------------------------------------------------------------------------- request construction


def plan_all_pages(page_count: int, chunk_size: int = CHUNK_SIZE) -> list[list[int]]:
    """Consecutive chunks covering pages 1..page_count exactly once."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    if page_count < 0:
        raise ValueError("page_count must be >= 0")
    return [list(range(s, min(s + chunk_size, page_count + 1))) for s in range(1, page_count + 1, chunk_size)]


def salted_prefix_text(chip_id: str) -> str:
    return f"[ablation run {chip_id}]\n" + prompts.extraction_prefix_text()


def salted_prefix(chip_id: str) -> dict[str, Any]:
    return prompts.developer_message(salted_prefix_text(chip_id))


def _text_format() -> dict[str, Any]:
    # Mirrors EmberClient.create_response so the free count matches what the billed call pre-flights.
    return {"format": {"type": "json_schema", "name": SCHEMA_NAME, "schema": load_schema(SCHEMA_NAME),
                       "strict": False}}


async def build_chunk_input(job: ChipJob, pages: Sequence[int], mode: str) -> list[dict[str, Any]]:
    media = await asyncio.to_thread(pdf_tools.build_page_media_blocks, job.pdf_path, list(pages), mode,
                                    extract.EXTRACT_DPI)
    user = prompts.build_extraction_user_message(
        chip_id=job.chip_id,
        part_number=job.part_number,
        vendor=job.vendor,
        expected_protocol=job.protocol,
        pages=list(pages),
        media_blocks=media,
    )
    return [salted_prefix(job.chip_id), user]


def _page_count(job: ChipJob) -> int:
    return pdf_tools.get_pdf_info(job.pdf_path).page_count


def _check_mode(mode: str) -> None:
    if mode not in pdf_tools.INGEST_MODES:
        raise ValueError(f"mode must be one of {sorted(pdf_tools.INGEST_MODES)}, got {mode!r}")


# --------------------------------------------------------------------------- estimate


@dataclass
class ChipEstimate:
    chip_id: str
    page_count: int
    chunks: int
    input_tokens: int
    est_output_tokens: int
    est_cost_usd: float
    chunks_over_preflight: int = 0


@dataclass
class BaselineEstimate:
    chips: list[ChipEstimate]
    total_input_tokens: int
    total_est_output_tokens: int
    total_est_cost_usd: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "chips": [vars(c) for c in self.chips],
            "total_input_tokens": self.total_input_tokens,
            "total_est_output_tokens": self.total_est_output_tokens,
            "total_est_cost_usd": self.total_est_cost_usd,
        }


def _cost(input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * INPUT_USD_PER_M + output_tokens * OUTPUT_USD_PER_M) / 1_000_000.0


async def estimate_baseline(
    client: Any,
    jobs: Sequence[ChipJob],
    *,
    mode: str,
    chunk_size: int = CHUNK_SIZE,
    est_output_tokens_per_chunk: int = DEFAULT_EST_OUTPUT_TOKENS_PER_CHUNK,
) -> BaselineEstimate:
    """Price the baseline with the free pre-flight count only (never calls ``create_response``)."""
    _check_mode(mode)
    text = _text_format()
    chips: list[ChipEstimate] = []
    for job in jobs:
        page_count = await asyncio.to_thread(_page_count, job)
        plan = plan_all_pages(page_count, chunk_size)
        counts = []
        for pages in plan:
            inp = await build_chunk_input(job, pages, mode)
            counts.append(int(await client.count_input_tokens(input=inp, text=text)))
        inp_total = sum(counts)
        out_total = est_output_tokens_per_chunk * len(plan)
        chips.append(ChipEstimate(
            chip_id=job.chip_id,
            page_count=page_count,
            chunks=len(plan),
            input_tokens=inp_total,
            est_output_tokens=out_total,
            est_cost_usd=round(_cost(inp_total, out_total), 6),
            chunks_over_preflight=sum(1 for c in counts if c > config.PREFLIGHT_MAX_INPUT_TOKENS),
        ))
    total_in = sum(c.input_tokens for c in chips)
    total_out = sum(c.est_output_tokens for c in chips)
    return BaselineEstimate(chips, total_in, total_out, round(_cost(total_in, total_out), 6))


# --------------------------------------------------------------------------- run


@dataclass
class ChipBaselineResult:
    chip_id: str
    status: str  # "done" | "skipped_checkpoint" | "partial" | "failed"
    chunks_done: int = 0
    chunks_total: int = 0
    wall_s: float = 0.0
    ir_path: Path | None = None
    error: str | None = None


@dataclass
class BaselineResult:
    chips: list[ChipBaselineResult]
    estimate: BaselineEstimate | None
    total_wall_s: float
    spent_usd: float
    stopped_for_cap: bool = False
    timing_path: Path | None = None
    notes: list[str] = field(default_factory=list)


class _CapReached(Exception):
    pass


def _baseline_spent(ledger: Any) -> float:
    return float(ledger.spent_by_stage().get(STAGE, 0.0))


def _valid_checkpoint(path: Path, chip_id: str) -> bool:
    ir = load_model(path, RegisterMapIR)
    return ir is not None and ir.chip_id == chip_id


async def run_baseline(
    client: Any,
    jobs: Sequence[ChipJob],
    *,
    work_dir: Path,
    mode: str,
    ledger: Any,
    cap_usd: float = config.ABLATION_BUDGET_CAP_USD,
    chunk_size: int = CHUNK_SIZE,
    force: bool = False,
    concurrency: int = 6,
    est_output_tokens_per_chunk: int = DEFAULT_EST_OUTPUT_TOKENS_PER_CHUNK,
) -> BaselineResult:
    """Run the all-``xhigh``/no-triage baseline under ``cap_usd`` (see module docstring)."""
    _check_mode(mode)
    root = Path(work_dir) / BASELINE_DIRNAME
    pending = [j for j in jobs if force or not _valid_checkpoint(root / j.chip_id / "ir_raw.json", j.chip_id)]
    already = _baseline_spent(ledger)
    estimate: BaselineEstimate | None = None
    if pending:
        estimate = await estimate_baseline(client, pending, mode=mode, chunk_size=chunk_size,
                                           est_output_tokens_per_chunk=est_output_tokens_per_chunk)
        if already + estimate.total_est_cost_usd > cap_usd:
            per_chip = ", ".join(f"{c.chip_id}=${c.est_cost_usd:.3f}" for c in estimate.chips)
            raise AblationBudgetError(
                f"ablation baseline estimate ${estimate.total_est_cost_usd:.3f} (+ ${already:.3f} already spent) "
                f"exceeds the ${cap_usd:.2f} cap; run fewer/shorter chips ({per_chip})"
            )

    schema = load_schema(SCHEMA_NAME)
    sem = asyncio.Semaphore(max(1, concurrency))
    stop = {"cap": False}

    async def run_chip(job: ChipJob) -> ChipBaselineResult:
        chip_dir = root / job.chip_id
        ckpt = chip_dir / "ir_raw.json"
        if job not in pending:
            return ChipBaselineResult(job.chip_id, "skipped_checkpoint", ir_path=ckpt)
        t0 = time.perf_counter()
        plan = plan_all_pages(await asyncio.to_thread(_page_count, job), chunk_size)
        done: list[tuple[list[int], bool, dict[str, Any]]] = []

        async def run_chunk(pages: list[int]) -> None:
            cache_path = chip_dir / "chunks" / f"p{'-'.join(map(str, pages))}.json"
            if not force:
                cached = load_json(cache_path)
                if isinstance(cached, dict) and cached.get("pages") == pages and isinstance(cached.get("payload"),
                                                                                           dict):
                    done.append((pages, False, cached["payload"]))
                    return
            inp = await build_chunk_input(job, pages, mode)
            try:
                async with sem:
                    if stop["cap"] or _baseline_spent(ledger) >= cap_usd:
                        stop["cap"] = True
                        raise _CapReached
                    response = await client.create_response(
                        chip_id=job.chip_id,
                        stage=STAGE,
                        effort=EFFORT,
                        input=inp,
                        schema_name=SCHEMA_NAME,
                        json_schema=schema,
                        max_output_tokens=MAX_OUTPUT_TOKENS,
                        pages=list(pages),
                        ingest_mode=mode,
                    )
            except ContextBudgetError:
                if len(pages) <= 1:
                    raise
                left, right = split_half(pages)
                log.warning("ablation: %s chunk %s over pre-flight guard; halving", job.chip_id, pages)
                await gather_all(run_chunk(left), run_chunk(right))
                return
            payload = response_payload(response)
            if not isinstance(payload, dict):
                payload = {}
            else:
                atomic_write_json(cache_path, {"pages": pages, "payload": payload})
            done.append((pages, False, payload))

        results = await asyncio.gather(*(run_chunk(p) for p in plan), return_exceptions=True)
        wall = time.perf_counter() - t0
        errors = [r for r in results if isinstance(r, BaseException)]
        done.sort(key=lambda c: c[0][0])
        res = ChipBaselineResult(job.chip_id, "done", chunks_done=len(done), chunks_total=len(plan), wall_s=wall)
        fatal = [e for e in errors if not isinstance(e, (_CapReached, BudgetExceededError))]
        if any(isinstance(e, BudgetExceededError) for e in errors):
            stop["cap"] = True
        if fatal:
            res.status, res.error = "failed", f"{type(fatal[0]).__name__}: {fatal[0]}"
        elif errors:
            res.status, res.error = "partial", "ablation budget cap reached"
        if res.status == "done":
            try:
                ir, conflicts = extract.merge_chunk_irs(job.chip_id, job.part_number, job.vendor, done,
                                                        expected_protocol=job.protocol)
            except Exception as exc:  # recorded; other chips continue
                res.status, res.error = "failed", f"{type(exc).__name__}: {exc}"
            else:
                atomic_write_json(chip_dir / "merge_conflicts.json", conflicts)
                write_model(ckpt, ir)  # written last: presence marks the chip complete
                res.ir_path = ckpt
        atomic_write_json(chip_dir / "status.json", {
            "chip_id": job.chip_id, "status": res.status, "chunks_done": res.chunks_done,
            "chunks_total": res.chunks_total, "wall_s": round(wall, 3), "error": res.error,
            "settings": {"effort": EFFORT, "chunk_size": chunk_size, "mode": mode, "triage": False,
                         "prefix_salt": f"[ablation run {job.chip_id}]"},
        })
        return res

    t_all = time.perf_counter()
    chip_results = list(await asyncio.gather(*(run_chip(j) for j in jobs)))
    total_wall = time.perf_counter() - t_all

    timing_path = root / "timing.json"
    timing = load_json(timing_path)
    chips_timing = dict(timing.get("chips", {})) if isinstance(timing, dict) else {}
    for r in chip_results:
        if r.status != "skipped_checkpoint":
            chips_timing[r.chip_id] = {"wall_s": round(r.wall_s, 3), "status": r.status}
    atomic_write_json(timing_path, {
        "chips": chips_timing,
        "total_wall_s": round(total_wall, 3) if pending else (timing or {}).get("total_wall_s", 0.0),
        "concurrency": concurrency,
    })
    notes = [f"{r.chip_id}: {r.status} ({r.error})" for r in chip_results if r.error]
    return BaselineResult(
        chips=chip_results,
        estimate=estimate,
        total_wall_s=total_wall,
        spent_usd=_baseline_spent(ledger),
        stopped_for_cap=stop["cap"],
        timing_path=timing_path,
        notes=notes,
    )


# --------------------------------------------------------------------------- summary


def _first_existing(paths: Sequence[Path]) -> Path | None:
    return next((p for p in paths if p.is_file()), None)


def _token_totals(records: Sequence[TraceRecord], chips: set[str], stages: set[str]) -> dict[str, Any]:
    sel = [r for r in records if r.chip_id in chips and r.stage in stages]
    return {
        "calls": len(sel),
        "input_tokens": sum(r.input_tokens for r in sel),
        "cached_tokens": sum(r.cached_tokens for r in sel),
        "output_tokens": sum(r.output_tokens for r in sel),
        "reasoning_tokens": sum(r.reasoning_tokens for r in sel),
        "cost_usd": round(sum(r.cost_usd for r in sel), 6),
    }


TRACE_RUN_GAP_S = 300.0


def _trace_wall(records: Sequence[TraceRecord], chip: str, stages: set[str]) -> float | None:
    """API wall span of the chip's most recent run, from trace timestamps (call end) and latencies.

    Calls are merged into clusters separated by > TRACE_RUN_GAP_S of idle time; the last cluster is the run that
    produced the current artifacts (earlier superseded runs are excluded).
    """
    spans = []
    for r in records:
        if r.chip_id != chip or r.stage not in stages:
            continue
        end = datetime.fromisoformat(r.timestamp_utc.replace("Z", "+00:00")).timestamp()
        spans.append((end - r.latency_ms / 1000.0, end))
    if not spans:
        return None
    spans.sort()
    start, stop = spans[0]
    for a, b in spans[1:]:
        if a - stop > TRACE_RUN_GAP_S:
            start, stop = a, b
        else:
            stop = max(stop, b)
    return round(stop - start, 3)


def _wall_from(path: Path) -> float | None:
    data = load_json(path)
    if isinstance(data, dict) and isinstance(data.get("wall_s"), (int, float)):
        return float(data["wall_s"])
    return None


def summarize_ablation(
    *,
    root: Path,
    chips: Sequence[str],
    trace_records: Sequence[TraceRecord],
    ground_truth_dir: Path,
) -> tuple[Ablation, dict[str, Any]]:
    """Score both arms from real artifacts; returns ``(Ablation, extras)``.

    ``extras`` = ``{"tokens": {"baseline": {...}, "cascade": {...}}, "notes": [...], "ir_paths": {...}}``.
    Wall time per arm is the SUM of per-chip ``wall_s`` (baseline: ``work/ablation_baseline/timing.json``;
    cascade: ``work/<chip>/timing.json``); a missing timing file contributes 0 and adds a note.
    """
    root = Path(root)
    work = root / "work"
    chip_list = list(chips)
    chip_set = set(chip_list)
    notes: list[str] = []

    base_paths: dict[str, Path] = {}
    casc_paths: dict[str, Path] = {}
    for chip in chip_list:
        bp = work / BASELINE_DIRNAME / chip / "ir_raw.json"
        if bp.is_file():
            base_paths[chip] = bp
        else:
            notes.append(f"{chip}: no baseline IR (scored as empty prediction)")
        cp = _first_existing([
            root / "generated_crates" / chip / "ir.json",
            root / "generated_crates_failed" / chip / "ir.json",
            work / chip / "ir_raw.json",
        ])
        if cp is not None:
            casc_paths[chip] = cp
        else:
            notes.append(f"{chip}: no cascade IR (scored as empty prediction)")

    gt_ids = {benchmark.load_ir(p).chip_id for p in Path(ground_truth_dir).glob("*.json")}
    for chip in chip_list:
        if chip not in gt_ids:
            notes.append(f"{chip}: no ground truth; excluded from F1")
    base_scores = benchmark.score_directory(base_paths, Path(ground_truth_dir))
    casc_scores = benchmark.score_directory(casc_paths, Path(ground_truth_dir))

    timing = load_json(work / BASELINE_DIRNAME / "timing.json")
    base_chips_t = timing.get("chips", {}) if isinstance(timing, dict) else {}
    base_wall = 0.0
    for chip in chip_list:
        w = base_chips_t.get(chip, {}).get("wall_s") if isinstance(base_chips_t.get(chip), dict) else None
        if isinstance(w, (int, float)):
            base_wall += float(w)
        else:
            notes.append(f"{chip}: no baseline wall time recorded (counted as 0)")
    casc_wall = 0.0
    for chip in chip_list:
        w = _wall_from(work / chip / "timing.json")
        if w is None:
            w = _trace_wall(trace_records, chip, set(CASCADE_STAGES))
            if w is None:
                notes.append(f"{chip}: no cascade timing.json or trace records (wall time counted as 0)")
                continue
            notes.append(f"{chip}: cascade wall time derived from trace.jsonl API call span ({w:.1f}s)")
        casc_wall += w

    records = list(trace_records)
    ablation = benchmark.build_ablation(
        chips=chip_list,
        records=records,
        baseline_scores=base_scores,
        cascade_scores=casc_scores,
        baseline_wall_s=base_wall,
        cascade_wall_s=casc_wall,
    )
    extras = {
        "tokens": {
            "baseline": _token_totals(records, chip_set, {STAGE}),
            "cascade": _token_totals(records, chip_set, set(CASCADE_STAGES)),
        },
        "baseline_total_wall_s": float(timing.get("total_wall_s", 0.0)) if isinstance(timing, dict) else 0.0,
        "ir_paths": {
            "baseline": {k: str(v) for k, v in base_paths.items()},
            "cascade": {k: str(v) for k, v in casc_paths.items()},
        },
        "notes": notes,
    }
    return ablation, extras
