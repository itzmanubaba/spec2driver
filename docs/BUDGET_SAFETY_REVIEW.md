# Budget Safety Review (adversarial)

Scope: `ember_client.py`, `ledger.py`, `cli.py`, `pipeline.py`, `healer.py`, `triage.py`, `extract.py`, plus
`config.py` where it feeds the cap. Reviewed at `main` @ `a2119b3`. The constraint: real Meta Model API spend
must never reach **$10.00** (disqualification). The local hard cap is **$8.50** (AGENTS.md §1, spec 01).

Machine-checked invariants are in `tests/test_architecture.py`. Two of them are `xfail(strict=True)` because of
finding **C2** below. Remove the markers once C2 is fixed.

Pricing used below (spec 01, `ledger.compute_cost_usd`): at or under 200K input tokens, $0.10/M input and
$0.50/M output. Above 200K input tokens, the whole request is billed at 3×.

Severity scale:
- **Critical**: the local cap can be bypassed outright.
- **High**: real spend can go unrecorded, in amounts that are unbounded or grow with the failure count.
- **Medium**: bounded under-reservation, or a sub-cap that can be overshot.
- **Low**: cents of waste, or a theoretical risk.

---

## Critical

### C1. The cap applies to one ledger file only; separate checkouts/roots each get their own $8.50
- **Where:** `config.py:80` (`ledger_db = repo_root/traces/ledger.db`), `config.py:13` and `cli.py:94`
  (`SPEC2DRIVER_ROOT`), `cli.py:99-103` (hidden `--root`). `.gitignore:19-21` keeps `ledger.db` out of git.
- **Scenario:** Two helper agents on different machines or clones (e.g. `remote/k2-*` branches) both run
  `spec2driver run`. Each `BudgetLedger` starts at $0 and allows up to $8.50, so the combined real spend can reach
  $17. The same happens if one person runs with `--root /tmp/x`, or deletes or loses `traces/ledger.db`.
  `trace.jsonl` is never reconciled into the DB, so a fresh DB next to an old trace also restarts at $0.
- **Fix:**
  1. On `BudgetLedger.__init__`, seed the spent amount from `max(DB sum, sum(trace.jsonl cost_usd))`.
  2. Refuse to start if `trace.jsonl` holds call_ids the DB does not.
  3. Make "only one machine holds the key" an explicit operating rule, and record it in AGENTS.md.
  4. Consider a fixed, per-key ledger location outside the repo (e.g. `~/.spec2driver/ledger.db`) that ignores
     `--root`.

### C2. A `NaN` hard cap turns the gate off (confirmed; strict-xfail tests)
- **Where:** `config.py:123-125`, `ledger.py:166-169`, `ledger.py:256`.
- **Scenario:** `SPEC2DRIVER_HARD_CAP_USD=nan` (a typo or a bad shell substitution). `float("nan") > 8.5` and
  `nan <= 0` are both False, so the value is accepted. In `reserve_budget`, `spent >= nan` and
  `spent + reserved + est >= nan` are also always False, so no reservation is ever refused. I verified this:
  `BudgetLedger(..., float('nan')).reserve_budget(estimated_cost_usd=100.0)` succeeds.
- **Fix:** In both places, use `if not (0 < cap <= DEFAULT_HARD_CAP_USD): raise ValueError`. This form rejects
  NaN, inf and negative values. Also write the `reserve_budget` check in the negated form,
  `if not (spent + reserved + est < cap): raise`, so a NaN fails closed.

## High

### H1. Timeouts and 5xx retries can bill several times but record nothing
- **Where:** `ember_client.py:432` (`_with_retries` wraps `responses.create`), `ember_client.py:194-197`
  (timeouts, transport errors and `TimeoutError` are retryable), `ember_client.py:34-35` (5xx retryable,
  `MAX_RETRIES=4`), `ember_client.py:40` (600 s read timeout), `ember_client.py:433-440` (on failure:
  `commit_call(... input_tokens=0, output_tokens=0, status="error")`).
- **Scenario:** An `xhigh` repair call finishes on the server after 600 s, but the client times out. That attempt
  is probably billed. The client retries up to 4 more times on the same single reservation, so up to 5 billed
  generations are covered by 1 reservation. If every attempt times out, the ledger records $0 and the reservation
  is deleted. A gateway 502/504 returned after the model has run behaves the same way. With 6 chips plus the
  triage/extract fan-out (see M3), one network blip can leave dozens of billed calls unrecorded.
- **Fix:**
  1. Do not retry `responses.create` on read-timeouts or 5xx after the request body was sent. Retry only on 429
     and on connect errors.
  2. On a terminal failure *after send*, charge the reservation estimate (commit `status="error"` with the
     estimated tokens) instead of zero.
  3. Re-reserve per attempt, so each retry passes the cap gate again.

### H2. Cancellation or Ctrl-C mid-call records $0
- **Where:** `ember_client.py:433-443`. The handler catches `BaseException`, which includes `CancelledError` and
  `KeyboardInterrupt`, then commits zero tokens or releases the reservation.
- **Scenario:** The user presses Ctrl-C during `spec2driver run`. `asyncio.run` cancels every in-flight
  `create_response`, and each one commits `$0 error`. Up to roughly 6×(windows per chip) requests were already
  accepted by the server and will be billed, but the ledger and `trace.jsonl` under-count them. The next run then
  starts with too much headroom.
- **Fix:** On `CancelledError` / `KeyboardInterrupt` after the send has started, commit the full reservation
  estimate as `status="error"` (a conservative over-count). Release with $0 only when the exception happened
  before the request was written, e.g. an `openai.APIConnectionError` during connect.

### H3. A process killed mid-call has its reservation swept after an hour; the spend is never recorded
- **Where:** `ledger.py:40` and `ledger.py:191-192`. The stale sweep runs in *every* `BudgetLedger.__init__`.
- **Scenario:** A run is OOM-killed or loses its terminal (SIGKILL/SIGHUP) with calls in flight. The reservations
  stay until any later process starts more than an hour later, which deletes them. The billed calls never reach
  `calls` or `trace.jsonl`. A second, *live* process could also lose its reservations: the worst-case call is
  5×600 s plus backoff (≈3,240 s, `ember_client.py:35-40`), which is close to the 3,600 s threshold.
- **Fix:** Convert stale reservations into `status="error"` call rows that charge their estimate, rather than
  deleting them. Raise the threshold above the maximum possible call time, or record a heartbeat PID and check
  whether it is still alive.

## Medium

### M1. Calls between 195K and 200K pre-flight tokens can tip into 3× billing that was never reserved
- **Where:** `ember_client.py:419` (`estimate = compute_cost_usd(preflight, 0, max_out)` uses the 1× rate,
  because `preflight <= 195,000`) and `ember_client.py:339-344` (when the count endpoint rejects `text`, the
  fallback counts `{model, input}` only, so the JSON-schema tokens are left out).
- **Scenario:** Extraction counts 194K tokens with the schema dropped from the count. The real billed input is
  over 200K (schema plus server-side differences), so the whole request costs 3×.
  - Repair: reserved ≈ $0.032, billed ≈ $0.097.
  - Extract: reserved ≈ $0.028, billed ≈ $0.083.

  `commit_call` records the real cost, so the trace is correct, but `spent` can pass the cap by the gap, and
  several concurrent calls multiply it.
- **Fix:** Reserve at the long-context rate whenever `preflight > 180_000`, or when the count was done without
  `text`. Alternatively, add a schema-size margin to `preflight` when `_count_accepts_text is False`.

### M2. Usage that is present but empty is billed at $0
- **Where:** `ember_client.py:218-232` and `ember_client.py:208-215`. `_int_attr` maps a missing or `None`
  field to 0. The conservative fallback at `ember_client.py:450` runs only when `usage is None`.
- **Scenario:** A proxy or SDK change returns `usage={}`, or `input_tokens=None`. The call is recorded as
  0 tokens and $0.
- **Fix:** If `usage.input_tokens == 0`, or `usage.input_tokens < 0.5 * preflight`, use
  `max(preflight, usage.input_tokens)` and charge the estimate. Log a warning.

### M3. Repair sub-cap ($1.50) is not atomic and ignores pending reservations
- **Where:** `healer.py:199-205`. It checks `spent_by_stage()["repair"]` (committed calls only) and *then* calls
  `create_response`. `pipeline.py:270` allows up to `--concurrency` (≤12, `cli.py:512`) chips to heal at once.
- **Scenario:** Repair spend is $1.49 and 12 chips pass the check at the same moment. That allows
  12×$0.032 ≈ $0.38 of overshoot, or ≈ $1.16 if M1 also applies. The *global* cap still holds, because
  reservations are atomic, but the repair allowance is overrun.
- **Fix:** Enforce the sub-cap inside `BudgetLedger.reserve_budget`. Add `stage_caps={"repair": 1.50,
  "ablation_baseline": 1.50}` and check `stage_spent + stage_reserved + est` in the same `BEGIN IMMEDIATE`
  transaction.

### M4. The ablation sub-cap is not enforced anywhere yet
- **Where:** `config.py` defines `ABLATION_BUDGET_CAP_USD`, but nothing references it. `cli.py:821-823` is a
  stub for now.
- **Scenario:** The Wave 5 ablation runner is added. All-`xhigh` calls with `max_output_tokens=32768`
  (`config.py MAX_OUTPUT_TOKENS["ablation_baseline"]`) run with only the global $8.50 gate, so one ablation could
  use up the production budget.
- **Fix:** Implement it with the ledger-level stage cap from M3. Add an architecture test that every
  `stage="ablation_baseline"` call site is reachable only through a path that checks
  `ABLATION_BUDGET_CAP_USD`.

## Low

### L1. `run --demo` re-pays triage and extract, and `demo-reset` guarantees a re-pay
- **Where:** `cli.py:529-531` (the demo uses `demo_output/work`, a separate checkpoint tree) and
  `scripts/demo_reset.py` (deletes it). Both use the same ledger, so the cap holds.
- **Scenario:** Every demo take spends the full triage + extract cost for the demo chips, even though `work/`
  already has valid checkpoints from the main run. Several rehearsal takes add up.
- **Fix:** Seed `demo_output/work/<chip>` from `work/<chip>` (copying `triage.json`, `ir_raw.json` and
  `extract_chunks/`). Before a demo, print the estimated spend and the remaining budget.

### L2. Triage has no per-window checkpoint
- **Where:** `triage.py:243` writes the checkpoint only after *all* windows succeed. `gather_all` re-raises if
  one window fails.
- **Scenario:** A 120-page datasheet has 1 window out of 12 fail (H1-type error). The other 11 paid windows are
  thrown away and re-paid on the next run. Extract caches per chunk (`extract.py:647`), but an empty or non-dict
  payload (`extract.py:646`) is not cached, so it is re-paid each run.
- **Fix:** Cache per-window results the same way `extract_chunks/` does.

### L3. Unbounded per-chip API fan-out
- **Where:** `cli.py:286-295` calls `triage_chip` / `extract_chip` without `semaphore=`, so `triage.py:202` and
  `extract.py:623` use `nullcontext`. `pipeline.py:238` limits the number of *chips*, not the number of calls.
- **Scenario:** 6 chips × ~10 windows means about 60 simultaneous reservations and requests. This is safe for
  the cap, because each reservation is atomic. But it maximises the blast radius of H1/H2, and it makes
  rate-limit (429) retries more likely.
- **Fix:** Pass one shared `asyncio.Semaphore` (for example, the pipeline's `concurrency`) into triage and
  extract.

### L4. If the trace append succeeds but `COMMIT` fails, the DB under-counts once the reservation is swept
- **Where:** `ledger.py:354-357`.
- **Scenario:** `_append_trace_line` fsyncs, then `COMMIT` raises (e.g. disk full). The trace has the line, the
  DB rolls back, and the reservation is still held. That is conservative until H3's sweep deletes it, after
  which the DB has forgotten a billed call.
- **Fix:** Fixed together with C1 (reconcile `trace.jsonl` into the DB on start-up).

---

## Checked and OK
- **Single choke point.** Only `ember_client.py` imports `openai` and calls `.responses.create` (tested). The
  SDK's own retries are disabled (`max_retries=0`, `ember_client.py:296`). `api_key` is never `None`, so there is
  no `OPENAI_API_KEY` fallback.
- **Concurrent CLI processes on the same root are safe for the cap.** `reserve_budget` and `commit_call` use
  SQLite `BEGIN IMMEDIATE` (`ledger.py:252`, `ledger.py:325`). Trace appends are serialised with
  `flock` + `O_APPEND`.
- **Pre-flight guard.** A count above 195,000 raises `ContextBudgetError` before any reservation
  (`ember_client.py:414-416`). Triage and extract split the batch recursively.
- **Reasoning effort is always explicit and a literal** (tested for all four call sites: `cli.py:432`,
  `triage.py:203`, `extract.py:624`, `healer.py:222`). `validate_effort` rejects `None` and `"none"`.
- **Missing usage (`None`) is charged conservatively** (`ember_client.py:448-450`); see M2 for the empty case.
- **Budget exhaustion stops scheduling.** `BudgetExceededError` stops new chips (`pipeline.py:286`), and
  `gather_all` lets in-flight siblings finish, so no paid calls are orphaned.
- **Documented test exception.** `config.py:16` `BASE_URL` is the one place outside `ember_client.py` that
  contains `api.meta.ai`. It is consumed only through `Settings.base_url` in `ember_client.py`, and
  `test_base_url_constant_only_consumed_via_settings` enforces that.
