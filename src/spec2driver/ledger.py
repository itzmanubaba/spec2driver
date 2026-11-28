"""Atomic budget ledger (spec 01 §3).

Two stores:

* ``traces/ledger.db`` — SQLite (WAL, ``BEGIN IMMEDIATE``) holding finalized calls and pending
  reservations. It is the authority for the pre-call hard-cap gate and is safe across threads,
  asyncio tasks (via ``asyncio.to_thread`` or direct calls) and processes.
* ``traces/trace.jsonl`` — the append-only hackathon trace artifact. One validated
  :class:`~spec2driver.models.TraceRecord` per line. It is never truncated or rewritten.

The trace line is appended *inside* the SQLite write transaction (before ``COMMIT``), so trace
order matches ``cumulative_spend_usd`` even across processes, and a failure can only ever make the
trace over-count (never silently drop a billed call).
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from spec2driver.config import DEFAULT_HARD_CAP_USD, LONG_CONTEXT_THRESHOLD
from spec2driver.models import TraceRecord

try:  # pragma: no cover - platform dependent
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

PricingTier = Literal["standard_le_200k", "long_gt_200k"]

# Stale reservations (left behind by a crashed process) are swept after this many seconds.
STALE_RESERVATION_S = 3600.0


class BudgetExceededError(RuntimeError):
    """Raised before any API call that could push cumulative spend to or past the hard cap."""


def compute_cost_usd(input_tokens: int, cached_tokens: int, output_tokens: int) -> float:
    """Exact spec-01 pricing. Above 200,000 input tokens the ENTIRE request is billed at 3x."""
    cached = min(max(0, cached_tokens), input_tokens)
    uncached = input_tokens - cached
    if input_tokens > LONG_CONTEXT_THRESHOLD:
        return (uncached * 0.30 + cached * 0.012 + output_tokens * 1.50) / 1_000_000.0
    return (uncached * 0.10 + cached * 0.004 + output_tokens * 0.50) / 1_000_000.0


def pricing_tier(input_tokens: int) -> PricingTier:
    return "long_gt_200k" if input_tokens > LONG_CONTEXT_THRESHOLD else "standard_le_200k"


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def summarize_records(records: Iterable[Mapping[str, Any]], hard_cap_usd: float) -> dict[str, Any]:
    """Aggregate trace-shaped records (dicts with TraceRecord keys) into a spend summary.

    Shared by :meth:`BudgetLedger.summary` and ``scripts/check_budget.py`` so both report the same
    numbers. Key names include the ``SpendSummary`` (benchmark report) field names.
    """
    ok_calls = error_calls = 0
    inp = cached = out = reasoning = over_200k = 0
    total = 0.0
    by_stage: dict[str, float] = {}
    for r in records:
        if r["status"] == "ok":
            ok_calls += 1
        else:
            error_calls += 1
        i = int(r["input_tokens"])
        inp += i
        cached += min(max(0, int(r["cached_tokens"])), i)
        out += int(r["output_tokens"])
        reasoning += int(r["reasoning_tokens"])
        if i > LONG_CONTEXT_THRESHOLD:
            over_200k += 1
        cost = float(r["cost_usd"])
        total += cost
        by_stage[r["stage"]] = by_stage.get(r["stage"], 0.0) + cost
    cache_hit_pct = (cached / inp * 100.0) if inp > 0 else 0.0
    return {
        "calls": ok_calls + error_calls,
        "ok_calls": ok_calls,
        "error_calls": error_calls,
        "input_tokens": inp,
        "cached_tokens": cached,
        "output_tokens": out,
        "reasoning_tokens": reasoning,
        "cache_hit_pct": cache_hit_pct,
        "calls_over_200k": over_200k,
        "total_cost_usd": total,
        "hard_cap_usd": hard_cap_usd,
        "remaining_usd": max(0.0, hard_cap_usd - total),
        "by_stage": dict(sorted(by_stage.items())),
        # SpendSummary-compatible aliases
        "total_calls": ok_calls + error_calls,
        "total_input_tokens": inp,
        "total_cached_tokens": cached,
        "total_output_tokens": out,
        "total_reasoning_tokens": reasoning,
    }


# One lock per resolved trace path, shared by every BudgetLedger instance in this process.
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock


_SCHEMA_CALLS = """
CREATE TABLE IF NOT EXISTS calls (
    call_id TEXT PRIMARY KEY,
    timestamp_utc TEXT NOT NULL,
    chip_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    model TEXT NOT NULL,
    reasoning_effort TEXT NOT NULL,
    ingest_mode TEXT NOT NULL,
    preflight_input_tokens INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    reasoning_tokens INTEGER NOT NULL,
    pricing_tier TEXT NOT NULL,
    cost_usd REAL NOT NULL,
    latency_ms INTEGER NOT NULL,
    status TEXT NOT NULL
)
"""
_SCHEMA_RESERVATIONS = """
CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    chip_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    estimated_cost_usd REAL NOT NULL,
    created_unix REAL NOT NULL
)
"""


class BudgetLedger:
    """SQLite-backed hard-cap gate plus append-only JSONL trace writer.

    Every operation opens its own short-lived connection, so a single instance may be shared by
    many threads / asyncio tasks, and several instances (or processes) may share one database.
    """

    def __init__(self, db_path: Path, trace_path: Path, hard_cap_usd: float = DEFAULT_HARD_CAP_USD):
        if not math.isfinite(hard_cap_usd) or not 0 < hard_cap_usd <= DEFAULT_HARD_CAP_USD:
            raise ValueError(f"hard_cap_usd={hard_cap_usd} must be finite and in (0, {DEFAULT_HARD_CAP_USD:.2f}]")
        self.db_path = Path(db_path)
        self.trace_path = Path(trace_path)
        self.hard_cap_usd = float(hard_cap_usd)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = _lock_for(self.trace_path)
        with self._lock:
            self._init_db()

    def _init_db(self) -> None:
        # Switching a fresh database to WAL can report "database is locked" without honoring the busy
        # timeout when several processes create it simultaneously, so retry briefly.
        for attempt in range(100):
            conn = self._connect()
            try:
                if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(_SCHEMA_CALLS)
                conn.execute(_SCHEMA_RESERVATIONS)
                conn.execute(
                    "DELETE FROM reservations WHERE created_unix < ?",
                    (datetime.now(UTC).timestamp() - STALE_RESERVATION_S,),
                )
                self.backfilled_calls = self._backfill_from_trace(conn)
                conn.execute("COMMIT")
                return
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                if "locked" not in str(exc).lower() or attempt == 99:
                    raise
            finally:
                conn.close()
            time.sleep(0.05)

    def _backfill_from_trace(self, conn: sqlite3.Connection) -> int:
        """The append-only trace.jsonl is the durable source of truth: any call recorded there but missing
        from SQLite (deleted/fresh DB, crash between trace append and DB commit) is re-inserted so the hard
        cap can never silently reset to $0."""
        if not self.trace_path.is_file():
            return 0
        known = {row[0] for row in conn.execute("SELECT call_id FROM calls")}
        added = 0
        for line in self.trace_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = TraceRecord.model_validate_json(line)
            except ValueError:
                continue
            if rec.call_id in known:
                continue
            conn.execute(
                "INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rec.call_id, rec.timestamp_utc, rec.chip_id, rec.stage, rec.model, rec.reasoning_effort,
                 rec.ingest_mode, rec.preflight_input_tokens, rec.input_tokens, rec.cached_tokens,
                 rec.output_tokens, rec.reasoning_tokens, rec.pricing_tier, rec.cost_usd, rec.latency_ms,
                 rec.status),
            )
            known.add(rec.call_id)
            added += 1
        return added

    # ------------------------------------------------------------------ internals

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @staticmethod
    def _spent(conn: sqlite3.Connection) -> float:
        return float(conn.execute("SELECT COALESCE(SUM(cost_usd), 0.0) FROM calls").fetchone()[0])

    @staticmethod
    def _reserved(conn: sqlite3.Connection) -> float:
        row = conn.execute("SELECT COALESCE(SUM(estimated_cost_usd), 0.0) FROM reservations").fetchone()
        return float(row[0])

    def _append_trace_line(self, line: str) -> None:
        data = (line + "\n").encode("utf-8")
        fd = os.open(self.trace_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                written = os.write(fd, data)
                if written != len(data):  # pragma: no cover - essentially impossible for small lines
                    raise OSError(f"short write to {self.trace_path}: {written}/{len(data)} bytes")
                os.fsync(fd)
            finally:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # ------------------------------------------------------------------ public API

    def reserve_budget(self, *, chip_id: str, stage: str, estimated_cost_usd: float) -> str:
        """Atomically reserve ``estimated_cost_usd``; returns a reservation id (also the call id).

        Raises :class:`BudgetExceededError` if ``spent + reserved + estimate >= hard_cap``.
        """
        est = float(estimated_cost_usd)
        if est < 0 or est != est:
            raise ValueError(f"estimated_cost_usd must be a non-negative number, got {estimated_cost_usd!r}")
        reservation_id = f"call-{uuid.uuid4().hex}"
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    spent = self._spent(conn)
                    reserved = self._reserved(conn)
                    if spent >= self.hard_cap_usd or spent + reserved + est >= self.hard_cap_usd:
                        raise BudgetExceededError(
                            f"budget cap ${self.hard_cap_usd:.2f} would be reached: spent=${spent:.6f} "
                            f"reserved=${reserved:.6f} estimate=${est:.6f} (chip={chip_id}, stage={stage})"
                        )
                    conn.execute(
                        "INSERT INTO reservations VALUES (?, ?, ?, ?, ?)",
                        (reservation_id, chip_id, stage, est, datetime.now(UTC).timestamp()),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
        return reservation_id

    def commit_call(
        self,
        reservation_id: str,
        *,
        chip_id: str,
        stage: str,
        model: str,
        reasoning_effort: str,
        ingest_mode: str,
        pages: Iterable[int],
        preflight_input_tokens: int,
        input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        reasoning_tokens: int,
        latency_ms: int,
        status: str,
        prompt_preview: str,
        response_preview: str,
    ) -> TraceRecord:
        """Finalize a call: exact cost from usage, replace the reservation, append one trace line."""
        input_tokens = max(0, int(input_tokens))
        cached_tokens = min(max(0, int(cached_tokens)), input_tokens)
        output_tokens = max(0, int(output_tokens))
        reasoning_tokens = max(0, int(reasoning_tokens))
        cost = compute_cost_usd(input_tokens, cached_tokens, output_tokens)
        # Validate everything BEFORE touching the database (cumulative filled in below).
        record = TraceRecord(
            timestamp_utc=utc_now_iso(),
            call_id=reservation_id,
            chip_id=chip_id,
            stage=stage,  # type: ignore[arg-type]
            model=model,
            reasoning_effort=reasoning_effort,  # type: ignore[arg-type]
            ingest_mode=ingest_mode,  # type: ignore[arg-type]
            pages=list(pages),
            preflight_input_tokens=max(0, int(preflight_input_tokens)),
            input_tokens=input_tokens,
            cached_tokens=cached_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            pricing_tier=pricing_tier(input_tokens),
            cost_usd=cost,
            cumulative_spend_usd=0.0,
            latency_ms=max(0, int(latency_ms)),
            status=status,  # type: ignore[arg-type]
            prompt_preview=prompt_preview,
            response_preview=response_preview,
        )
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute("DELETE FROM reservations WHERE reservation_id = ?", (reservation_id,))
                    conn.execute(
                        "INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            record.call_id,
                            record.timestamp_utc,
                            record.chip_id,
                            record.stage,
                            record.model,
                            record.reasoning_effort,
                            record.ingest_mode,
                            record.preflight_input_tokens,
                            record.input_tokens,
                            record.cached_tokens,
                            record.output_tokens,
                            record.reasoning_tokens,
                            record.pricing_tier,
                            record.cost_usd,
                            record.latency_ms,
                            record.status,
                        ),
                    )
                    record = TraceRecord.model_validate(
                        {**record.model_dump(), "cumulative_spend_usd": self._spent(conn)}
                    )
                    # Append while still holding the SQLite write lock: global trace ordering, and
                    # if the append fails we roll back (reservation stays held = conservative).
                    self._append_trace_line(json.dumps(record.model_dump(mode="json"), ensure_ascii=False))
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
        return record

    def release_reservation(self, reservation_id: str) -> None:
        """Delete a pending reservation (failed call that never billed). Idempotent."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM reservations WHERE reservation_id = ?", (reservation_id,))
                conn.execute("COMMIT")
            finally:
                conn.close()

    def total_spent_usd(self) -> float:
        conn = self._connect()
        try:
            return self._spent(conn)
        finally:
            conn.close()

    def reserved_usd(self) -> float:
        conn = self._connect()
        try:
            return self._reserved(conn)
        finally:
            conn.close()

    def pending_reservations(self) -> int:
        conn = self._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0])
        finally:
            conn.close()

    def spent_by_stage(self) -> dict[str, float]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT stage, SUM(cost_usd) FROM calls GROUP BY stage ORDER BY stage").fetchall()
        finally:
            conn.close()
        return {stage: float(total) for stage, total in rows}

    def summary(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute("SELECT * FROM calls ORDER BY rowid")]
            reserved = self._reserved(conn)
        finally:
            conn.close()
        out = summarize_records(rows, self.hard_cap_usd)
        out["reserved_usd"] = reserved
        out["remaining_usd"] = max(0.0, self.hard_cap_usd - out["total_cost_usd"] - reserved)
        return out
