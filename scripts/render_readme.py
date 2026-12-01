#!/usr/bin/env python3
"""Render README.md from docs/README.template.md using ONLY real pipeline artifacts.

Honest-metrics contract (AGENTS.md): every number in the rendered README is computed from
artifacts on disk — never from defaults:

* ``traces/benchmark_report.json``  (required; validated as ``BenchmarkReport``)
* ``traces/trace.jsonl``            (required; every line validated as ``TraceRecord``)
* ``work/*/verify_report.json`` and/or ``generated_crates*/*/ir.json`` (required: per-chip results)
* ``work/*/triage.json``            (optional; per-chip kept/total pages)
* ``datasheets/manifest.json``      (optional; vendor names)

Placeholder syntax in the template:
* ``{{path.to.value}}`` — scalar from the render context.
* ``{{table:name}}``    — generated markdown table.

Every unresolved placeholder is an error. If a required artifact is missing the script exits
non-zero, unless ``--allow-missing`` is passed, in which case placeholders that depend on the
missing artifact render as ``n/a`` (unknown placeholders are still errors).

Exit codes: 0 = rendered / up to date; 1 = missing artifact, invalid artifact, unresolved
placeholder, or (with ``--check``) stale README.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

try:
    from spec2driver.benchmark import read_trace, spend_summary
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from spec2driver.benchmark import read_trace, spend_summary

from pydantic import BaseModel, ValidationError

from spec2driver.config import DEFAULT_HARD_CAP_USD, LONG_CONTEXT_THRESHOLD
from spec2driver.models import BenchmarkReport, RegisterMapIR, TraceRecord, TriageResult, VerifyReport

NA = "n/a"
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.:\-]+)\s*\}\}")
PRODUCTION_STAGES = ("triage", "extract", "repair")
STAGE_ORDER = ("smoke", "triage", "extract", "repair", "ablation_baseline")
EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max")
INPUT_PRICE = {False: 0.10, True: 0.30}
CACHED_PRICE = {False: 0.004, True: 0.012}


class RenderError(RuntimeError):
    """Raised for any condition that must abort rendering (missing/invalid artifact, bad template)."""


def money(x: float) -> str:
    return f"{x:,.4f}"


def pct(x: float) -> str:
    return f"{x:.1f}"


def ratio(x: float) -> str:
    return f"{x:.3f}"


def integer(x: int) -> str:
    return f"{x:,}"


def mark(ok: bool | None) -> str:
    if ok is None:
        return NA
    return "✅" if ok else "❌"


def md_table(headers: list[str], rows: Iterable[list[str]], align: list[str] | None = None) -> str:
    align = align or ["l"] + ["r"] * (len(headers) - 1)
    sep = [":---" if a == "l" else "---:" if a == "r" else ":---:" for a in align]
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(sep) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


@dataclass
class ChipArtifacts:
    chip_id: str
    verify: VerifyReport | None = None
    ir: RegisterMapIR | None = None
    ir_failed_dir: bool = False
    triage: TriageResult | None = None


@dataclass
class Artifacts:
    root: Path
    report: BenchmarkReport | None = None
    trace: list[TraceRecord] | None = None
    prod_trace: list[TraceRecord] | None = None
    manifest: dict[str, dict] = field(default_factory=dict)
    chips: dict[str, ChipArtifacts] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)

    @property
    def has_chip_results(self) -> bool:
        return any(c.verify is not None or c.ir is not None for c in self.chips.values())


def _rel(root: Path, p: Path) -> str:
    try:
        return str(p.relative_to(root))
    except ValueError:
        return str(p)


def _load_model[ModelT: BaseModel](model: type[ModelT], path: Path, root: Path) -> ModelT:
    try:
        return model.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError) as exc:
        raise RenderError(f"invalid artifact {_rel(root, path)}: {exc}") from exc


def load_artifacts(root: Path) -> Artifacts:
    art = Artifacts(root=root)

    report_path = root / "traces" / "benchmark_report.json"
    if report_path.is_file():
        art.report = _load_model(BenchmarkReport, report_path, root)
    else:
        art.missing.append(_rel(root, report_path))

    trace_path = root / "traces" / "trace.jsonl"
    if trace_path.is_file():
        try:
            records = read_trace(trace_path)
        except (ValidationError, ValueError) as exc:
            raise RenderError(f"invalid artifact {_rel(root, trace_path)}: {exc}") from exc
        if records:
            art.trace = records
            from spec2driver.benchmark import load_demo_windows, production_records

            art.prod_trace = production_records(records, load_demo_windows(root))
        else:
            art.missing.append(f"{_rel(root, trace_path)} (file has no records)")
    else:
        art.missing.append(_rel(root, trace_path))

    manifest_path = root / "datasheets" / "manifest.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise RenderError(f"invalid artifact {_rel(root, manifest_path)}: {exc}") from exc
        for entry in data.get("chips", []):
            if isinstance(entry, dict) and "chip_id" in entry:
                art.manifest[str(entry["chip_id"])] = entry

    def chip(cid: str) -> ChipArtifacts:
        return art.chips.setdefault(cid, ChipArtifacts(chip_id=cid))

    for path in sorted((root / "work").glob("*/verify_report.json")):
        vr = _load_model(VerifyReport, path, root)
        chip(path.parent.name).verify = vr
    for path in sorted((root / "work").glob("*/triage.json")):
        cid = path.parent.name
        if cid in art.chips or (root / "generated_crates" / cid).is_dir():
            chip(cid).triage = _load_model(TriageResult, path, root)
    for sub, failed in (("generated_crates", False), ("generated_crates_failed", True)):
        for path in sorted((root / sub).glob("*/ir.json")):
            c = chip(path.parent.name)
            if c.ir is None:
                c.ir = _load_model(RegisterMapIR, path, root)
                c.ir_failed_dir = failed
    if art.report is not None:
        for cid in art.report.corpus_summary.failed_chips:
            chip(cid)

    if not art.has_chip_results:
        art.missing.append("work/*/verify_report.json or generated_crates/*/ir.json (per-chip results)")
    return art


@dataclass
class Agg:
    calls: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, r: TraceRecord) -> None:
        self.calls += 1
        self.input_tokens += r.input_tokens
        self.cached_tokens += min(r.cached_tokens, r.input_tokens)
        self.output_tokens += r.output_tokens
        self.reasoning_tokens += r.reasoning_tokens
        self.cost_usd += r.cost_usd

    @property
    def cache_hit_pct(self) -> float:
        return 100.0 * self.cached_tokens / self.input_tokens if self.input_tokens else 0.0


def aggregate(records: Iterable[TraceRecord], key: Callable[[TraceRecord], str]) -> dict[str, Agg]:
    out: dict[str, Agg] = {}
    for r in records:
        out.setdefault(key(r), Agg()).add(r)
    return out


def _ordered(groups: dict[str, Agg], order: tuple[str, ...]) -> list[tuple[str, Agg]]:
    known = [(k, groups[k]) for k in order if k in groups]
    extra = sorted((k, v) for k, v in groups.items() if k not in order)
    return known + extra


def cache_savings_usd(records: Iterable[TraceRecord]) -> float:
    total = 0.0
    for r in records:
        long = r.input_tokens > LONG_CONTEXT_THRESHOLD
        cached = min(r.cached_tokens, r.input_tokens)
        total += cached * (INPUT_PRICE[long] - CACHED_PRICE[long]) / 1_000_000.0
    return total


def table_spend(groups: list[tuple[str, Agg]], label: str, total_cost: float) -> str:
    rows = []
    tot = Agg()
    for name, a in groups:
        tot.calls += a.calls
        tot.input_tokens += a.input_tokens
        tot.cached_tokens += a.cached_tokens
        tot.output_tokens += a.output_tokens
        tot.reasoning_tokens += a.reasoning_tokens
        tot.cost_usd += a.cost_usd
        share = 100.0 * a.cost_usd / total_cost if total_cost else 0.0
        rows.append(
            [
                f"`{name}`",
                integer(a.calls),
                integer(a.input_tokens),
                integer(a.cached_tokens),
                pct(a.cache_hit_pct),
                integer(a.output_tokens),
                integer(a.reasoning_tokens),
                money(a.cost_usd),
                pct(share),
            ]
        )
    rows.append(
        [
            "**Total**",
            f"**{integer(tot.calls)}**",
            f"**{integer(tot.input_tokens)}**",
            f"**{integer(tot.cached_tokens)}**",
            f"**{pct(tot.cache_hit_pct)}**",
            f"**{integer(tot.output_tokens)}**",
            f"**{integer(tot.reasoning_tokens)}**",
            f"**{money(tot.cost_usd)}**",
            f"**{pct(100.0 if total_cost else 0.0)}**",
        ]
    )
    headers = [label, "Calls", "Input tok", "Cached tok", "Cache hit %", "Output tok", "Reasoning tok",
               "Cost ($)", "Share %"]
    return md_table(headers, rows)


def table_corpus(art: Artifacts) -> str:
    assert art.trace is not None
    cost_by_chip = aggregate((r for r in (art.prod_trace or []) if r.stage in PRODUCTION_STAGES), lambda r: r.chip_id)
    failed = set(art.report.corpus_summary.failed_chips) if art.report else set()
    rows = []
    for cid in sorted(art.chips):
        c = art.chips[cid]
        vendor = (art.manifest.get(cid) or {}).get("vendor") or (c.ir.vendor if c.ir else None) or NA
        pages = f"{len(c.triage.kept_pages)}/{c.triage.page_count}" if c.triage is not None else NA
        regs = integer(len(c.ir.registers)) if c.ir else NA
        v = c.verify
        if v is None:
            healed = NA
        elif v.healed_on_attempt is not None:
            healed = f"yes (attempt {v.healed_on_attempt})"
        else:
            healed = "no"
        cost = money(cost_by_chip[cid].cost_usd) if cid in cost_by_chip else NA
        name = f"`{cid}`" + (" ⚠️ failed" if cid in failed else "")
        rows.append(
            [
                name,
                str(vendor),
                pages,
                regs,
                mark(v.gate1a_pass if v else None),
                mark(v.gate1b_pass if v else None),
                mark(v.gate2_pass if v else None),
                healed,
                cost,
            ]
        )
    headers = ["Chip", "Vendor", "Pages kept/total", "Registers", "Gate 1a", "Gate 1b", "Gate 2", "Healed",
               "Cost ($)"]
    return md_table(headers, rows, ["l", "l", "r", "r", "c", "c", "c", "l", "r"])


def table_gate3(report: BenchmarkReport) -> str:
    g = report.gate3_ground_truth
    rows = []
    for s in sorted(g.per_chip, key=lambda s: s.chip_id):
        rows.append(
            [
                f"`{s.chip_id}`",
                integer(s.gt_registers),
                integer(s.pred_registers),
                integer(s.matched_registers),
                ratio(s.register_precision),
                ratio(s.register_recall),
                ratio(s.register_f1),
                ratio(s.reset_value_accuracy),
                ratio(s.access_mode_accuracy),
                ratio(s.bitfield_span_f1),
            ]
        )
    m = g.macro_avg
    rows.append(
        [
            "**Macro avg**",
            "",
            "",
            "",
            f"**{ratio(m.register_precision)}**",
            f"**{ratio(m.register_recall)}**",
            f"**{ratio(m.register_f1)}**",
            f"**{ratio(m.reset_value_accuracy)}**",
            f"**{ratio(m.access_mode_accuracy)}**",
            f"**{ratio(m.bitfield_span_f1)}**",
        ]
    )
    headers = ["Chip", "GT regs", "Pred regs", "Matched", "Precision", "Recall", "Register F1",
               "Reset acc", "Access acc", "Bitfield F1"]
    return md_table(headers, rows)


def table_ablation(report: BenchmarkReport, trace: list[TraceRecord] | None) -> str:
    a = report.ablation
    if a is None:
        return "_Ablation not yet run — `traces/benchmark_report.json` has `ablation: null`. Run `spec2driver ablation`._"
    n = len(a.chips)
    rows = [
        ["Total cost ($)", money(a.baseline_cost_usd), money(a.cascade_cost_usd)],
        [
            "Cost per chip ($)",
            money(a.baseline_cost_usd / n) if n else NA,
            money(a.cascade_cost_usd / n) if n else NA,
        ],
    ]
    if trace is not None:
        chips = set(a.chips)
        base = Agg()
        casc = Agg()
        for r in trace:
            if r.chip_id not in chips:
                continue
            if r.stage == "ablation_baseline":
                base.add(r)
            elif r.stage in PRODUCTION_STAGES:
                casc.add(r)
        rows += [
            ["API calls", integer(base.calls), integer(casc.calls)],
            ["Input tokens", integer(base.input_tokens), integer(casc.input_tokens)],
            ["Cached input tokens", integer(base.cached_tokens), integer(casc.cached_tokens)],
            ["Cache hit %", pct(base.cache_hit_pct), pct(casc.cache_hit_pct)],
            ["Output tokens", integer(base.output_tokens), integer(casc.output_tokens)],
            ["Reasoning tokens", integer(base.reasoning_tokens), integer(casc.reasoning_tokens)],
        ]
    rows += [
        ["Register F1 (macro)", ratio(a.baseline_register_f1), ratio(a.cascade_register_f1)],
        ["Bitfield span F1 (macro)", ratio(a.baseline_bitfield_f1), ratio(a.cascade_bitfield_f1)],
        ["Wall clock (s)", f"{a.baseline_wall_s:,.2f}", f"{a.cascade_wall_s:,.2f}"],
    ]
    table = md_table(["Metric", "All-`xhigh`, no triage (baseline)", "Cascade (production)"], rows)
    chip_names = ", ".join(f"`{c}`" for c in a.chips)
    return f"{table}\n\nChips: {chip_names}. Cost reduction: **{a.cost_reduction_x:.2f}x**."


@dataclass
class Context:
    values: dict[str, str] = field(default_factory=dict)
    missing_namespaces: set[str] = field(default_factory=set)


def build_context(art: Artifacts) -> Context:
    ctx = Context()
    v = ctx.values
    report, trace = art.report, art.trace

    if report is not None:
        cs = report.corpus_summary
        v.update(
            {
                "report.generated_at_utc": report.generated_at_utc,
                "corpus.total_chips": integer(cs.total_chips),
                "corpus.total_pdf_pages": integer(cs.total_pdf_pages),
                "corpus.kept_pages_after_triage": integer(cs.kept_pages_after_triage),
                "corpus.dropped_pages": integer(cs.total_pdf_pages - cs.kept_pages_after_triage),
                "corpus.pages_dropped_pct": pct(cs.pages_dropped_pct),
                "corpus.gate1a_pass_count": integer(cs.gate1a_pass_count),
                "corpus.gate1b_pass_count": integer(cs.gate1b_pass_count),
                "corpus.gate2_pass_count": integer(cs.gate2_pass_count),
                "corpus.healed_chips_count": integer(cs.healed_chips_count),
                "corpus.failed_count": integer(len(cs.failed_chips)),
                "corpus.failed_chips_list": (
                    "\n".join(f"- `{c}` — did not pass all gates after 2 repair retries; isolated in "
                              f"`generated_crates_failed/{c}/`." for c in sorted(cs.failed_chips))
                    if cs.failed_chips
                    else "- None: every chip in the corpus passed Gates 1a, 1b and 2."
                ),
            }
        )
        m = report.gate3_ground_truth.macro_avg
        v.update(
            {
                "gate3.chip_count": integer(len(report.gate3_ground_truth.per_chip)),
                "gate3.macro.register_precision": ratio(m.register_precision),
                "gate3.macro.register_recall": ratio(m.register_recall),
                "gate3.macro.register_f1": ratio(m.register_f1),
                "gate3.macro.reset_value_accuracy": ratio(m.reset_value_accuracy),
                "gate3.macro.access_mode_accuracy": ratio(m.access_mode_accuracy),
                "gate3.macro.bitfield_span_f1": ratio(m.bitfield_span_f1),
            }
        )
        v["table:gate3"] = table_gate3(report)
        v["table:ablation"] = table_ablation(report, art.prod_trace)
        v["ablation.cost_reduction_x"] = (
            f"{report.ablation.cost_reduction_x:.2f}" if report.ablation is not None else "not measured (ablation not run)"
        )
    else:
        ctx.missing_namespaces |= {"report", "corpus", "gate3", "ablation", "table:gate3", "table:ablation"}

    if trace is not None:
        s = spend_summary(trace, DEFAULT_HARD_CAP_USD)
        total = s.total_cost_usd
        v.update(
            {
                "spend.total_calls": integer(s.total_calls),
                "spend.error_calls": integer(sum(1 for r in trace if r.status == "error")),
                "spend.total_input_tokens": integer(s.total_input_tokens),
                "spend.total_cached_tokens": integer(s.total_cached_tokens),
                "spend.uncached_input_tokens": integer(s.total_input_tokens - s.total_cached_tokens),
                "spend.cache_hit_pct": pct(s.cache_hit_pct),
                "spend.total_output_tokens": integer(s.total_output_tokens),
                "spend.total_reasoning_tokens": integer(s.total_reasoning_tokens),
                "spend.calls_over_200k": integer(s.calls_over_200k),
                "spend.max_input_tokens": integer(max(r.input_tokens for r in trace)),
                "spend.max_preflight_tokens": integer(max(r.preflight_input_tokens for r in trace)),
                "spend.total_cost_usd": money(total),
                "spend.hard_cap_usd": money(s.hard_cap_usd),
                "spend.remaining_usd": money(max(0.0, s.hard_cap_usd - total)),
                "spend.cap_used_pct": pct(100.0 * total / s.hard_cap_usd if s.hard_cap_usd else 0.0),
                "spend.cache_savings_usd": money(cache_savings_usd(trace)),
                "spend.first_call_utc": min(r.timestamp_utc for r in trace),
                "spend.last_call_utc": max(r.timestamp_utc for r in trace),
            }
        )
        archive_files = sorted((art.root / "traces" / "archive").glob("*.jsonl"))
        archived = []
        for path in archive_files:
            try:
                archived.extend(read_trace(path))
            except (ValidationError, ValueError) as exc:
                raise RenderError(f"invalid artifact {_rel(art.root, path)}: {exc}") from exc
        archived_cost = sum(r.cost_usd for r in archived)
        v.update(
            {
                "spend.archived_calls": integer(len(archived)),
                "spend.archived_cost_usd": money(archived_cost),
                "spend.archived_files": integer(len(archive_files)),
                "spend.all_branches_cost_usd": money(total + archived_cost),
            }
        )
        v["table:spend_by_stage"] = table_spend(
            _ordered(aggregate(trace, lambda r: r.stage), STAGE_ORDER), "Stage", total
        )
        v["table:spend_by_effort"] = table_spend(
            _ordered(aggregate(trace, lambda r: r.reasoning_effort), EFFORT_ORDER), "Reasoning effort", total
        )
    else:
        ctx.missing_namespaces |= {"spend", "table:spend_by_stage", "table:spend_by_effort"}

    if report is not None and trace is not None:
        cs = report.corpus_summary
        prod = [r for r in (art.prod_trace or []) if r.stage in PRODUCTION_STAGES]
        prod_cost = sum(r.cost_usd for r in prod)
        v.update(
            {
                "unit.production_cost_usd": money(prod_cost),
                "unit.cost_per_chip_usd": money(prod_cost / cs.total_chips) if cs.total_chips else NA,
                "unit.cost_per_page_usd": money(prod_cost / cs.total_pdf_pages) if cs.total_pdf_pages else NA,
                "unit.cost_per_kept_page_usd": (
                    money(prod_cost / cs.kept_pages_after_triage) if cs.kept_pages_after_triage else NA
                ),
                "unit.chips_per_dollar": f"{cs.total_chips / prod_cost:,.1f}" if prod_cost else NA,
            }
        )
    else:
        ctx.missing_namespaces.add("unit")

    if trace is not None and art.has_chip_results:
        v["table:corpus"] = table_corpus(art)
        v["chips.table_rows"] = integer(len(art.chips))
        total_regs = sum(len(c.ir.registers) for c in art.chips.values() if c.ir)
        v["chips.total_registers"] = integer(total_regs)
    else:
        ctx.missing_namespaces |= {"table:corpus", "chips"}
    return ctx


def _namespace(key: str) -> str:
    return key if key.startswith("table:") else key.split(".", 1)[0]


def render_template(template: str, ctx: Context, *, allow_missing: bool) -> str:
    unresolved: list[str] = []

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key in ctx.values:
            return ctx.values[key]
        if allow_missing and _namespace(key) in ctx.missing_namespaces:
            return NA
        unresolved.append(key)
        return m.group(0)

    out = PLACEHOLDER_RE.sub(sub, template)
    if unresolved:
        uniq = sorted(set(unresolved))
        raise RenderError("unresolved template placeholder(s): " + ", ".join("{{" + k + "}}" for k in uniq))
    return out


def render(root: Path, *, allow_missing: bool = False, template_path: Path | None = None) -> str:
    template_path = template_path or (root / "docs" / "README.template.md")
    if not template_path.is_file():
        raise RenderError(f"template not found: {_rel(root, template_path)}")
    art = load_artifacts(root)
    if art.missing and not allow_missing:
        raise RenderError(
            "required artifact(s) missing — refusing to render README with fabricated numbers:\n  - "
            + "\n  - ".join(art.missing)
            + "\nRun the pipeline (spec2driver run / bench / ablation) or pass --allow-missing to render n/a."
        )
    ctx = build_context(art)
    header = (
        "<!-- GENERATED by scripts/render_readme.py from docs/README.template.md and real artifacts. "
        "Do not edit by hand. -->\n"
    )
    return header + render_template(template_path.read_text(encoding="utf-8"), ctx, allow_missing=allow_missing)


def atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="repo root")
    parser.add_argument("--template", type=Path, default=None, help="template path (default docs/README.template.md)")
    parser.add_argument("--output", type=Path, default=None, help="output path (default <root>/README.md)")
    parser.add_argument("--allow-missing", action="store_true", help="render n/a for missing artifacts")
    parser.add_argument("--check", action="store_true", help="exit 1 if README.md differs from a fresh render")
    args = parser.parse_args(argv)

    root: Path = args.root.resolve()
    output: Path = args.output or (root / "README.md")
    try:
        text = render(root, allow_missing=args.allow_missing, template_path=args.template)
    except RenderError as exc:
        print(f"render_readme: ERROR: {exc}", file=sys.stderr)
        return 1

    if args.check:
        current = output.read_text(encoding="utf-8") if output.is_file() else None
        if current != text:
            print(f"render_readme: {output} is stale; run scripts/render_readme.py", file=sys.stderr)
            return 1
        print(f"render_readme: {output} is up to date")
        return 0

    atomic_write(output, text)
    print(f"render_readme: wrote {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
