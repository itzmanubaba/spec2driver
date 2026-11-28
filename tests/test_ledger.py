from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path

import jsonschema
import pytest

from spec2driver.ledger import (
    BudgetExceededError,
    BudgetLedger,
    compute_cost_usd,
    pricing_tier,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _ledger(tmp_path: Path, cap: float = 8.50) -> BudgetLedger:
    return BudgetLedger(tmp_path / "ledger.db", tmp_path / "trace.jsonl", hard_cap_usd=cap)


def _commit(ledger: BudgetLedger, rid: str, *, inp: int = 1000, cached: int = 0, out: int = 100,
            stage: str = "extract", status: str = "ok"):
    return ledger.commit_call(
        rid, chip_id="bme280", stage=stage, model="muse-ember-1.0", reasoning_effort="low",
        ingest_mode="png", pages=[1, 2], preflight_input_tokens=inp, input_tokens=inp,
        cached_tokens=cached, output_tokens=out, reasoning_tokens=out // 2, latency_ms=12,
        status=status, prompt_preview="developer: prefix", response_preview="{}",
    )


# ----------------------------------------------------------------------------- pricing


def test_cliff_at_200k_exact():
    assert compute_cost_usd(199_999, 0, 0) == pytest.approx(0.0199999)
    assert compute_cost_usd(200_000, 0, 0) == pytest.approx(0.02)
    # 200,001 is billed IN FULL at 3x
    assert compute_cost_usd(200_001, 0, 0) == pytest.approx(0.0600003)
    assert compute_cost_usd(200_001, 0, 1000) == pytest.approx((200_001 * 0.30 + 1000 * 1.50) / 1e6)
    assert compute_cost_usd(200_000, 0, 1000) == pytest.approx((200_000 * 0.10 + 1000 * 0.50) / 1e6)
    assert pricing_tier(199_999) == "standard_le_200k"
    assert pricing_tier(200_000) == "standard_le_200k"
    assert pricing_tier(200_001) == "long_gt_200k"


def test_cached_discount_math():
    # $0.004 / 1M cached vs $0.10 / 1M uncached (standard tier, <= 200K)
    assert compute_cost_usd(200_000, 200_000, 0) == pytest.approx(200_000 * 0.004 / 1e6)
    assert compute_cost_usd(200_000, 0, 0) == pytest.approx(200_000 * 0.10 / 1e6)
    assert compute_cost_usd(100_000, 100_000, 0) == pytest.approx(0.0004)
    assert compute_cost_usd(100_000, 0, 0) == pytest.approx(0.01)
    assert compute_cost_usd(100_000, 40_000, 2_000) == pytest.approx(
        (60_000 * 0.10 + 40_000 * 0.004 + 2_000 * 0.50) / 1e6
    )
    # long-context cached rate
    assert compute_cost_usd(300_000, 100_000, 0) == pytest.approx((200_000 * 0.30 + 100_000 * 0.012) / 1e6)
    assert compute_cost_usd(0, 0, 1_000_000) == pytest.approx(0.50)


def test_cached_clamped_to_input_and_nonnegative():
    assert compute_cost_usd(1000, 5000, 0) == pytest.approx(compute_cost_usd(1000, 1000, 0))
    assert compute_cost_usd(1000, -5, 0) == pytest.approx(compute_cost_usd(1000, 0, 0))


# ----------------------------------------------------------------------------- ledger basics


def test_reserve_commit_and_trace_schema(tmp_path):
    ledger = _ledger(tmp_path)
    r1 = ledger.reserve_budget(chip_id="bme280", stage="extract", estimated_cost_usd=0.01)
    rec1 = _commit(ledger, r1, inp=10_000, cached=4_000, out=1_000)
    r2 = ledger.reserve_budget(chip_id="bme280", stage="triage", estimated_cost_usd=0.01)
    rec2 = _commit(ledger, r2, inp=250_000, out=10, stage="triage")

    assert rec1.call_id == r1
    assert rec1.cost_usd == pytest.approx(compute_cost_usd(10_000, 4_000, 1_000))
    assert rec1.cumulative_spend_usd == pytest.approx(rec1.cost_usd)
    assert rec2.pricing_tier == "long_gt_200k"
    assert rec2.cumulative_spend_usd == pytest.approx(rec1.cost_usd + rec2.cost_usd)
    assert ledger.pending_reservations() == 0
    assert ledger.total_spent_usd() == pytest.approx(rec2.cumulative_spend_usd)
    assert ledger.spent_by_stage() == pytest.approx({"extract": rec1.cost_usd, "triage": rec2.cost_usd})

    schema = json.loads((REPO_ROOT / "schemas" / "trace_record.schema.json").read_text())
    lines = (tmp_path / "trace.jsonl").read_text().splitlines()
    assert len(lines) == 2
    for line in lines:
        jsonschema.validate(json.loads(line), schema)

    s = ledger.summary()
    assert s["calls"] == 2 and s["ok_calls"] == 2 and s["error_calls"] == 0
    assert s["input_tokens"] == 260_000 and s["cached_tokens"] == 4_000
    assert s["cache_hit_pct"] == pytest.approx(4_000 / 260_000 * 100)
    assert s["calls_over_200k"] == 1
    assert s["total_cost_usd"] == pytest.approx(ledger.total_spent_usd())


def test_trace_is_append_only_across_instances(tmp_path):
    a = _ledger(tmp_path)
    _commit(a, a.reserve_budget(chip_id="x", stage="smoke", estimated_cost_usd=0.001), stage="smoke")
    b = _ledger(tmp_path)  # re-opening must not truncate anything
    _commit(b, b.reserve_budget(chip_id="x", stage="smoke", estimated_cost_usd=0.001), stage="smoke")
    assert len((tmp_path / "trace.jsonl").read_text().splitlines()) == 2
    assert b.summary()["calls"] == 2


def test_release_reservation_frees_budget(tmp_path):
    ledger = _ledger(tmp_path, cap=0.10)
    rid = ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.08)
    with pytest.raises(BudgetExceededError):
        ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.05)
    ledger.release_reservation(rid)
    ledger.release_reservation(rid)  # idempotent
    assert ledger.pending_reservations() == 0
    assert ledger.reserved_usd() == 0
    ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.05)
    assert not (tmp_path / "trace.jsonl").exists() or (tmp_path / "trace.jsonl").read_text() == ""


def test_refuse_at_cap_boundary(tmp_path):
    ledger = _ledger(tmp_path, cap=0.10)
    with pytest.raises(BudgetExceededError):
        ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.10)  # == cap refused
    rid = ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.099)
    # Actual billed cost can exceed the estimate; once spent >= cap everything is refused.
    _commit(ledger, rid, inp=1_000_000, out=0)  # $0.10
    assert ledger.total_spent_usd() >= 0.10
    with pytest.raises(BudgetExceededError):
        ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.0)


def test_error_record_costs_nothing(tmp_path):
    ledger = _ledger(tmp_path)
    rid = ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=1.0)
    rec = _commit(ledger, rid, inp=0, out=0, status="error")
    assert rec.status == "error" and rec.cost_usd == 0
    assert ledger.pending_reservations() == 0
    s = ledger.summary()
    assert s["error_calls"] == 1 and s["ok_calls"] == 0 and s["total_cost_usd"] == 0


def test_invalid_record_rejected_before_db(tmp_path):
    ledger = _ledger(tmp_path)
    rid = ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.01)
    with pytest.raises(ValueError):
        _commit(ledger, rid, stage="not_a_stage")
    assert ledger.pending_reservations() == 1  # untouched; caller releases
    assert ledger.summary()["calls"] == 0
    assert not (tmp_path / "trace.jsonl").exists() or (tmp_path / "trace.jsonl").read_text() == ""


def test_double_commit_rejected(tmp_path):
    ledger = _ledger(tmp_path)
    rid = ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.01)
    _commit(ledger, rid)
    with pytest.raises(Exception):  # noqa: B017 - sqlite IntegrityError
        _commit(ledger, rid)
    assert ledger.summary()["calls"] == 1
    assert len((tmp_path / "trace.jsonl").read_text().splitlines()) == 1


def test_cap_above_safety_limit_rejected(tmp_path):
    with pytest.raises(ValueError):
        _ledger(tmp_path, cap=9.0)


# ----------------------------------------------------------------------------- concurrency


async def test_concurrent_stress_never_exceeds_cap(tmp_path):
    cap = 0.05
    # Two instances on one db, driven from worker threads (cross-process: see test below).
    ledgers = [_ledger(tmp_path, cap), _ledger(tmp_path, cap)]
    est = 0.004  # 20 tasks * $0.004 = $0.08 demand vs $0.05 cap
    refused = 0
    lock = threading.Lock()

    async def worker(i: int) -> None:
        nonlocal refused
        ledger = ledgers[i % 2]
        for _ in range(3):
            try:
                rid = await asyncio.to_thread(ledger.reserve_budget, chip_id=f"c{i}", stage="extract",
                                              estimated_cost_usd=est)
            except BudgetExceededError:
                with lock:
                    refused += 1
                return
            await asyncio.sleep(0)
            # actual cost <= reservation: 30,000 in + 2,000 out = $0.004
            await asyncio.to_thread(_commit, ledger, rid, inp=30_000, cached=0, out=2_000)

    await asyncio.gather(*(worker(i) for i in range(20)))

    total = ledgers[0].total_spent_usd()
    assert total < cap
    assert refused > 0
    assert ledgers[0].pending_reservations() == 0
    lines = [json.loads(x) for x in (tmp_path / "trace.jsonl").read_text().splitlines()]
    assert len(lines) == ledgers[0].summary()["calls"]
    assert sum(x["cost_usd"] for x in lines) == pytest.approx(total)
    # trace order matches cumulative spend (appended inside the write transaction)
    cums = [x["cumulative_spend_usd"] for x in lines]
    assert cums == sorted(cums)
    assert cums[-1] == pytest.approx(total)


_PROC_WORKER = """
import sys
from pathlib import Path
from spec2driver.ledger import BudgetExceededError, BudgetLedger
d = Path(sys.argv[1])
ledger = BudgetLedger(d / "ledger.db", d / "trace.jsonl", hard_cap_usd=0.05)
for i in range(40):
    try:
        rid = ledger.reserve_budget(chip_id="p", stage="extract", estimated_cost_usd=0.004)
    except BudgetExceededError:
        break
    ledger.commit_call(rid, chip_id="p", stage="extract", model="m", reasoning_effort="low",
                       ingest_mode="png", pages=[1], preflight_input_tokens=30000, input_tokens=30000,
                       cached_tokens=0, output_tokens=2000, reasoning_tokens=0, latency_ms=1,
                       status="ok", prompt_preview="", response_preview="")
"""


def test_cross_process_never_exceeds_cap(tmp_path):
    # Separate processes do not share the in-process lock: BEGIN IMMEDIATE alone must hold the cap.
    procs = [subprocess.Popen([sys.executable, "-c", _PROC_WORKER, str(tmp_path)]) for _ in range(3)]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    ledger = _ledger(tmp_path, 0.05)
    assert ledger.total_spent_usd() < 0.05
    assert ledger.summary()["calls"] == 12  # floor-ish: 12 * $0.004 = $0.048 < $0.05
    assert ledger.pending_reservations() == 0
    lines = [json.loads(x) for x in (tmp_path / "trace.jsonl").read_text().splitlines()]
    assert len(lines) == 12
    cums = [x["cumulative_spend_usd"] for x in lines]
    assert cums == sorted(cums)


# ----------------------------------------------------------------------------- check_budget.py


def _load_check_budget():
    spec = importlib.util.spec_from_file_location("check_budget", REPO_ROOT / "scripts" / "check_budget.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_check_budget_missing_and_empty(tmp_path, capsys):
    cb = _load_check_budget()
    assert cb.main([str(tmp_path / "nope.jsonl")]) == 0
    assert "$0.000000" in capsys.readouterr().out
    (tmp_path / "empty.jsonl").write_text("")
    assert cb.main([str(tmp_path / "empty.jsonl")]) == 0
    assert cb.main([str(tmp_path / "empty.jsonl"), "--require-cache-hits"]) == 1


def test_check_budget_totals_and_failures(tmp_path, capsys):
    cb = _load_check_budget()
    ledger = _ledger(tmp_path)
    _commit(ledger, ledger.reserve_budget(chip_id="x", stage="extract", estimated_cost_usd=0.01),
            inp=10_000, cached=5_000, out=100)
    _commit(ledger, ledger.reserve_budget(chip_id="x", stage="triage", estimated_cost_usd=0.01),
            inp=10_000, cached=0, out=100, stage="triage")
    trace = tmp_path / "trace.jsonl"
    assert cb.main([str(trace), "--require-cache-hits"]) == 0
    out = capsys.readouterr().out
    assert "cache_hit_pct:      25.00%" in out
    assert "calls:              2" in out

    assert cb.main([str(trace), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total_cost_usd"] == pytest.approx(ledger.total_spent_usd())
    assert set(data["by_stage"]) == {"extract", "triage"}

    # over cap
    assert cb.main([str(trace), "--hard-cap", "0.000001"]) == 1
    # an invalid line
    with trace.open("a") as fh:
        fh.write('{"not": "a trace record"}\n')
    assert cb.main([str(trace)]) == 1


def test_ledger_backfills_from_trace_when_db_deleted(tmp_path) -> None:
    from spec2driver.ledger import BudgetLedger

    db, trace = tmp_path / "ledger.db", tmp_path / "trace.jsonl"
    led = BudgetLedger(db, trace, 1.0)
    rid = led.reserve_budget(chip_id="c", stage="extract", estimated_cost_usd=0.01)
    led.commit_call(rid, chip_id="c", stage="extract", model="muse-ember-1.0", reasoning_effort="low",
                    ingest_mode="png", pages=[1], preflight_input_tokens=100, input_tokens=1_000_000,
                    cached_tokens=0, output_tokens=0, reasoning_tokens=0, latency_ms=1, status="ok",
                    prompt_preview="", response_preview="")
    spent = led.total_spent_usd()
    assert spent > 0
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"ledger.db{suffix}").unlink(missing_ok=True)
    fresh = BudgetLedger(db, trace, 1.0)
    assert fresh.backfilled_calls == 1
    assert fresh.total_spent_usd() == pytest.approx(spent)
    assert BudgetLedger(db, trace, 1.0).backfilled_calls == 0


@pytest.mark.parametrize("cap", [float("nan"), float("inf"), 0.0, -1.0, 8.51])
def test_ledger_rejects_bad_caps(tmp_path, cap) -> None:
    from spec2driver.ledger import BudgetLedger

    with pytest.raises(ValueError):
        BudgetLedger(tmp_path / "l.db", tmp_path / "t.jsonl", cap)
