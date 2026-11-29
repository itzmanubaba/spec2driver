"""Property-based invariants (Hypothesis) for the budget ledger, Gate 3 scoring, codegen and the repair patcher."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from spec2driver.benchmark import score_chip
from spec2driver.codegen import render_crate
from spec2driver.errors import BudgetExceededError
from spec2driver.healer_patch import apply_patch
from spec2driver.ledger import BudgetLedger, compute_cost_usd
from spec2driver.models import RegisterMapIR, RepairPatch

REPO = Path(__file__).resolve().parents[1]
GROUND_TRUTH = {
    p.stem: RegisterMapIR.model_validate_json(p.read_text(encoding="utf-8"))
    for p in sorted((REPO / "ground_truth").glob("*.json"))
}
CHIPS = st.sampled_from(sorted(GROUND_TRUTH))
CAP = 0.05

reserve_commit = st.tuples(
    st.just("commit"), st.integers(0, 150_000), st.integers(0, 30_000), st.floats(1.0, 3.0)
)
reserve_release = st.tuples(st.just("release"), st.integers(0, 150_000), st.integers(0, 30_000), st.just(1.0))
reserve_hold = st.tuples(st.just("hold"), st.integers(0, 150_000), st.integers(0, 30_000), st.just(1.0))
OPS = st.lists(st.one_of(reserve_commit, reserve_release, reserve_hold), min_size=1, max_size=25)


def _commit(ledger: BudgetLedger, rid: str, inp: int, out: int) -> None:
    ledger.commit_call(
        rid, chip_id="prop", stage="extract", model="muse-ember-1.0", reasoning_effort="low", ingest_mode="png",
        pages=[1], preflight_input_tokens=inp, input_tokens=inp, cached_tokens=0, output_tokens=out,
        reasoning_tokens=0, latency_ms=1, status="ok", prompt_preview="p", response_preview="r",
    )


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(OPS)
def test_ledger_never_lets_spend_plus_holds_reach_the_cap(ops: list[tuple[str, int, int, float]]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ledger = BudgetLedger(Path(tmp) / "l.db", Path(tmp) / "t.jsonl", hard_cap_usd=CAP)
        committed = 0.0
        for kind, inp, out, factor in ops:
            actual = compute_cost_usd(inp, 0, out)
            estimate = actual * factor
            before = ledger.total_spent_usd() + ledger.reserved_usd()
            try:
                rid = ledger.reserve_budget(chip_id="prop", stage="extract", estimated_cost_usd=estimate)
            except BudgetExceededError:
                assert before + estimate >= CAP
                continue
            if kind == "commit":
                _commit(ledger, rid, inp, out)
                committed += actual
            elif kind == "release":
                ledger.release_reservation(rid)
            assert ledger.total_spent_usd() + ledger.reserved_usd() < CAP
        assert ledger.total_spent_usd() == pytest.approx(committed)
        trace = Path(tmp) / "t.jsonl"
        lines = [json.loads(x) for x in trace.read_text().splitlines()] if trace.exists() else []
        cumulative = [r["cumulative_spend_usd"] for r in lines]
        assert cumulative == sorted(cumulative)
        assert sum(r["cost_usd"] for r in lines) == pytest.approx(committed)


@pytest.mark.parametrize("chip", sorted(GROUND_TRUTH))
def test_ground_truth_scores_perfectly_against_itself(chip: str) -> None:
    s = score_chip(GROUND_TRUTH[chip], GROUND_TRUTH[chip]).score
    assert (s.register_precision, s.register_recall, s.register_f1) == (1.0, 1.0, 1.0)
    assert (s.reset_value_accuracy, s.access_mode_accuracy, s.bitfield_span_f1) == (1.0, 1.0, 1.0)


@settings(max_examples=80, deadline=None)
@given(CHIPS, st.data())
def test_dropping_registers_keeps_precision_and_bounds_every_metric(chip: str, data: st.DataObject) -> None:
    gt = GROUND_TRUTH[chip]
    keep = data.draw(st.lists(st.sampled_from(gt.registers), min_size=1, unique_by=lambda r: r.address_int))
    pred = gt.model_copy(update={"registers": sorted(keep, key=lambda r: r.address_int)})
    s = score_chip(pred, gt).score
    assert s.register_precision == 1.0
    assert s.register_recall == pytest.approx(len(keep) / len(gt.registers), abs=1e-4)
    for value in s.model_dump().values():
        if isinstance(value, float):
            assert 0.0 <= value <= 1.0


@settings(max_examples=25, deadline=None)
@given(CHIPS, st.randoms(use_true_random=False))
def test_codegen_is_byte_identical_regardless_of_register_order(chip: str, rnd) -> None:
    gt = GROUND_TRUTH[chip]
    shuffled = list(gt.registers)
    rnd.shuffle(shuffled)
    assert render_crate(gt) == render_crate(gt)
    assert render_crate(gt.model_copy(update={"registers": shuffled})) == render_crate(gt)


@settings(max_examples=80, deadline=None)
@given(CHIPS, st.data())
def test_apply_patch_is_idempotent(chip: str, data: st.DataObject) -> None:
    gt = GROUND_TRUTH[chip]
    deletable = [r.address for r in gt.registers]
    deletes = data.draw(st.lists(st.sampled_from(deletable), unique=True, max_size=min(4, len(deletable) - 1)))
    upserts = data.draw(st.lists(st.sampled_from(gt.registers), unique_by=lambda r: r.address_int, max_size=4))
    upserts = [r.model_copy(update={"reset_value": None}) for r in upserts]
    patch = RepairPatch(
        diagnosis="property test", upsert_registers=upserts, delete_register_addresses=deletes,
        updated_bus=None, updated_chip_id_check=None, updated_init_sequence=None,
    )
    once = apply_patch(gt, patch)
    assert apply_patch(once, patch) == once
    assert [r.address_int for r in once.registers] == sorted(r.address_int for r in once.registers)


@pytest.mark.parametrize("chip", sorted(GROUND_TRUTH))
def test_empty_patch_is_identity(chip: str) -> None:
    gt = GROUND_TRUTH[chip]
    empty = RepairPatch(
        diagnosis="noop", upsert_registers=[], delete_register_addresses=[], updated_bus=None,
        updated_chip_id_check=None, updated_init_sequence=None,
    )
    ordered = gt.model_copy(update={"registers": sorted(gt.registers, key=lambda r: r.address_int)})
    assert apply_patch(gt, empty) == ordered
