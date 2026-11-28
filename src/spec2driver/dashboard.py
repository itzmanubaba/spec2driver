"""Rich live terminal telemetry for `spec2driver run` / `smoke` (spec 07 §1).

`Dashboard` is a pure rendering object: feed it `pipeline.PipelineEvent`s via `update()` and ledger
summaries via `set_spend()`, then hand it to `rich.live.Live` (it implements `__rich__`). It never
touches the terminal itself, so it renders identically into `Console(record=True)` in tests.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from spec2driver.config import DEFAULT_HARD_CAP_USD, MODEL_ID

UNCACHED_INPUT_USD_PER_M = 0.10
CACHED_INPUT_USD_PER_M = 0.004

COLUMNS = (
    "Chip",
    "Pages (Kept/Total)",
    "Stage",
    "Effort",
    "Gate 1a",
    "Gate 1b",
    "Gate 2",
    "Retries",
    "Cost ($)",
)

_STAGE_STYLE = {
    "queued": "dim",
    "triage": "cyan",
    "extract": "blue",
    "codegen": "magenta",
    "verify": "yellow",
    "repair": "bold yellow",
    "done": "bold green",
    "failed": "bold red",
}
_TERMINAL = frozenset({"done", "failed"})


def tokens_saved_usd(cached_tokens: int) -> float:
    """USD saved by prompt caching vs paying the uncached input rate for the same tokens."""
    return max(0, int(cached_tokens)) * (UNCACHED_INPUT_USD_PER_M - CACHED_INPUT_USD_PER_M) / 1_000_000.0


def gate_badge(value: bool | None, *, stage: str | None = None) -> Text:
    if value is True:
        return Text("✓", style="bold green")
    if value is False:
        return Text("✗", style="bold red")
    if stage in _TERMINAL:
        return Text("-", style="dim")
    return Text("…", style="dim")


@dataclass
class _Row:
    chip_id: str
    stage: str = "queued"
    effort: str | None = None
    pages_kept: int | None = None
    pages_total: int | None = None
    gate1a: bool | None = None
    gate1b: bool | None = None
    gate2: bool | None = None
    retries: int = 0
    cost_usd: float = 0.0
    error: str | None = None


class Dashboard:
    """Header banner + per-chip worker table + footer summary."""

    def __init__(
        self,
        *,
        title: str = "spec2driver",
        model: str = MODEL_ID,
        hard_cap_usd: float = DEFAULT_HARD_CAP_USD,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.title = title
        self.model = model
        self.hard_cap_usd = hard_cap_usd
        self._clock = clock
        self._t0 = clock()
        self._t_end: float | None = None
        self.rows: dict[str, _Row] = {}
        self.healed: set[str] = set()
        self._repaired: set[str] = set()
        self.spend_usd = 0.0
        self.cache_hit_pct = 0.0
        self.cached_tokens = 0
        self.calls = 0

    # ------------------------------------------------------------------ inputs

    def update(self, event: Any) -> None:
        """Apply a `PipelineEvent` (or any object with the same attributes)."""
        row = self.rows.get(event.chip_id)
        if row is None:
            row = self.rows[event.chip_id] = _Row(event.chip_id)
        for name in ("stage", "effort", "pages_kept", "pages_total", "gate1a", "gate1b", "gate2",
                     "retries", "cost_usd", "error"):
            setattr(row, name, getattr(event, name, getattr(row, name)))
        if row.stage == "repair":
            self._repaired.add(row.chip_id)
        if row.stage == "done" and row.chip_id in self._repaired:
            self.healed.add(row.chip_id)

    def set_spend(self, summary: Mapping[str, Any]) -> None:
        """Apply a `BudgetLedger.summary()` / `summarize_records()` dict."""
        self.spend_usd = float(summary.get("total_cost_usd", 0.0) or 0.0)
        self.cache_hit_pct = float(summary.get("cache_hit_pct", 0.0) or 0.0)
        self.cached_tokens = int(summary.get("cached_tokens", summary.get("total_cached_tokens", 0)) or 0)
        self.calls = int(summary.get("calls", summary.get("total_calls", 0)) or 0)
        if "hard_cap_usd" in summary:
            self.hard_cap_usd = float(summary["hard_cap_usd"])

    def finish(self) -> None:
        self._t_end = self._clock()

    # ------------------------------------------------------------------ derived

    @property
    def elapsed_s(self) -> float:
        return (self._t_end if self._t_end is not None else self._clock()) - self._t0

    def counts(self) -> dict[str, int]:
        passed = sum(1 for r in self.rows.values() if r.stage == "done")
        failed = sum(1 for r in self.rows.values() if r.stage == "failed")
        healed = sum(1 for c in self.healed if self.rows[c].stage == "done")
        return {
            "passed": passed,
            "healed": healed,
            "failed": failed,
            "running": len(self.rows) - passed - failed,
            "total": len(self.rows),
        }

    # ------------------------------------------------------------------ rendering

    def render_header(self) -> Panel:
        pct_cap = (self.spend_usd / self.hard_cap_usd * 100.0) if self.hard_cap_usd else 0.0
        spend_style = "bold green" if pct_cap < 50 else "bold yellow" if pct_cap < 90 else "bold red"
        line = Text.assemble(
            ("Model ", "dim"), (self.model, "bold"),
            ("   Hard Cap ", "dim"), (f"${self.hard_cap_usd:.2f}", "bold"),
            ("   Spend ", "dim"), (f"${self.spend_usd:.4f}", spend_style),
            ("   Cache Hit ", "dim"), (f"{self.cache_hit_pct:.1f}%", "bold cyan"),
            ("   Tokens Saved ", "dim"),
            (f"{self.cached_tokens:,} (${tokens_saved_usd(self.cached_tokens):.4f})", "bold cyan"),
            ("   Calls ", "dim"), (str(self.calls), "bold"),
        )
        return Panel(line, title=f"[bold]{self.title}[/bold]", border_style="cyan")

    def render_table(self) -> Table:
        table = Table(expand=True, header_style="bold", show_lines=False)
        for col in COLUMNS:
            justify = "right" if col in {"Retries", "Cost ($)", "Pages (Kept/Total)"} else (
                "center" if col.startswith("Gate") else "left")
            table.add_column(col, justify=justify, no_wrap=True)
        for chip_id in sorted(self.rows):
            r = self.rows[chip_id]
            kept = "?" if r.pages_kept is None else str(r.pages_kept)
            total = "?" if r.pages_total is None else str(r.pages_total)
            stage = Text(r.stage, style=_STAGE_STYLE.get(r.stage, ""))
            if chip_id in self.healed and r.stage == "done":
                stage.append(" (healed)", style="green")
            table.add_row(
                chip_id,
                f"{kept}/{total}" if (r.pages_kept is not None or r.pages_total is not None) else "-",
                stage,
                r.effort or "-",
                gate_badge(r.gate1a, stage=r.stage),
                gate_badge(r.gate1b, stage=r.stage),
                gate_badge(r.gate2, stage=r.stage),
                str(r.retries),
                f"{r.cost_usd:.4f}",
            )
        return table

    def render_footer(self) -> Text:
        c = self.counts()
        return Text.assemble(
            ("Passed ", "dim"), (str(c["passed"]), "bold green"),
            ("   Healed ", "dim"), (str(c["healed"]), "bold yellow"),
            ("   Failed ", "dim"), (str(c["failed"]), "bold red"),
            ("   Running ", "dim"), (str(c["running"]), "bold"),
            ("   Elapsed ", "dim"), (f"{self.elapsed_s:.1f}s", "bold"),
        )

    def __rich__(self) -> Group:
        return Group(self.render_header(), self.render_table(), self.render_footer())


__all__ = ["COLUMNS", "Dashboard", "gate_badge", "tokens_saved_usd"]
