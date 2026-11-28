# Spec 01 — Meta Model API Contract & Budget Ledger

## 1. Meta Model API Verified Specifications
- **Base URL:** `https://api.meta.ai/v1`
- **Primary Endpoint:** Responses API (`POST https://api.meta.ai/v1/responses`) via `openai.AsyncOpenAI(base_url="https://api.meta.ai/v1", api_key=os.environ["MODEL_API_KEY"])`.
- **Pre-flight Token Count Endpoint:** `POST https://api.meta.ai/v1/responses/input_tokens` (returns `{"input_tokens": int}` without generating output or incurring generation billing).
- **Model ID:** `muse-ember-1.0` (Standard mode only).
- **Context Window:** `1,048,576` tokens (shared across input + output; server does NOT auto-truncate and returns HTTP 400 on overflow).
- **Max Output Tokens:** `524,288` tokens (reasoning tokens count toward `max_output_tokens` and billed `output_tokens`).
- **Rate Limits:** `3,000 RPM` / `4,000,000 TPM`.

### Exact Pricing Table (`muse-ember-1.0`)
| Tier | Trigger Condition | Uncached Input | Cached Input | Output (incl. Reasoning) |
| :--- | :--- | :--- | :--- | :--- |
| **Standard** | `input_tokens <= 200,000` | `$0.10 / 1M` | `$0.004 / 1M` | `$0.50 / 1M` |
| **Long-Context** | `input_tokens > 200,000` *(billed in FULL)* | `$0.30 / 1M` | `$0.012 / 1M` | `$1.50 / 1M` |

**Cost Formula (Exact):**
```python
def compute_cost_usd(input_tokens: int, cached_tokens: int, output_tokens: int) -> float:
    cached = min(max(0, cached_tokens), input_tokens)
    uncached = input_tokens - cached
    if input_tokens > 200_000:
        return (uncached * 0.30 + cached * 0.012 + output_tokens * 1.50) / 1_000_000.0
    return (uncached * 0.10 + cached * 0.004 + output_tokens * 0.50) / 1_000_000.0
```

---

## 2. Mandatory Request Invariants (`src/spec2driver/ember_client.py`)
Every request sent through `EmberClient.create_response(...)` MUST enforce:
1. **Explicit `reasoning.effort`:**
   - Allowed values: `{"minimal", "low", "medium", "high", "xhigh", "max"}`.
   - Raise `ValueError` immediately if `effort` is `None`, empty, or `"none"`.
   - Always pass `reasoning={"effort": effort, "summary": "concise"}`.
2. **Stateless Execution:**
   - Always pass `store=False`.
   - Do NOT rely on `previous_response_id` across batch workers.
3. **No Unsupported Parameters:**
   - NEVER pass `stop`, `logit_bias`, `logprobs`, `truncation`, `temperature`, or `prompt_cache_retention`.
   - Prompt caching is automatic on Meta Model API when the leading `input` messages are byte-identical.
4. **Pre-Flight Token Count Guard (`<= 195,000`):**
   - Before calling `client.responses.create(...)`, call `POST https://api.meta.ai/v1/responses/input_tokens` with the exact `model` and `input` (and `text` schema if supported by the count endpoint; fall back cleanly to `{model, input}` if `text` is rejected by count endpoint).
   - If `preflight_input_tokens > 195_000`, raise `ContextBudgetError(preflight_input_tokens)` WITHOUT calling `/v1/responses`. Callers (`triage.py`, `extract.py`) MUST catch `ContextBudgetError` and split the page batch in half.
5. **Generous `max_output_tokens` by Stage:**
   - Stage 1 Triage (`minimal`): `4096`
   - Stage 2 Extraction (`low`): `16384`
   - Stage 4 Repair (`xhigh`): `24576`
   - Stage 5 Ablation (`xhigh`): `32768`
6. **Structured JSON Output:**
   - Use Responses API `text={"format": {"type": "json_schema", "name": schema_name, "schema": json_schema, "strict": False}}` (or strict if schema satisfies strict subset; validate with Pydantic regardless and run a clean JSON-fence stripper if needed).
   - Note: Test `json_schema` strictness on the Day 1 live smoke call; if Meta's Responses API requires `additionalProperties: false` on all objects for `strict: True`, ensure all schemas include `additionalProperties: false` or use `strict: False` + Pydantic validation.
7. **Retry Policy:**
   - Retry HTTP `429`, `500`, `502`, `503`, `504`, and connection timeouts up to 4 times with jittered exponential backoff (`1s, 2s, 4s, 8s`), honoring `Retry-After` if present.
   - NEVER retry HTTP `400` or `BudgetExceededError`.

---

## 3. Atomic Budget Ledger (`src/spec2driver/ledger.py`)
Meta's billing alert only sends an email and does NOT stop API calls. Crossing `$10.00` disqualifies the hackathon entry.

### Storage
1. **SQLite Database (`traces/ledger.db`)** with WAL mode and `BEGIN IMMEDIATE` transactions for concurrency safety.
2. **Append-Only Trace Log (`traces/trace.jsonl`)** — validated against `schemas/trace_record.schema.json`. This file IS the required hackathon prompt/token trace submission artifact.

### Pre-Call Gate & Post-Call Reconciliation
1. **Pre-call (`reserve_budget`):**
   - Acquire `BEGIN IMMEDIATE` lock on `traces/ledger.db`.
   - Read `spent_usd + reserved_usd`.
   - Compute conservative reservation estimate from `preflight_input_tokens` + `estimated_output_tokens`.
   - If `spent_usd + reserved_usd + est_cost >= HARD_CAP_USD` (default `$8.50`), rollback and raise `BudgetExceededError`.
   - Insert pending reservation row and commit.
2. **Post-call (`commit_call`):**
   - Parse exact response usage:
     - `input_tokens = response.usage.input_tokens`
     - `cached_tokens = getattr(response.usage.input_tokens_details, "cached_tokens", 0) or 0`
     - `output_tokens = response.usage.output_tokens`
     - `reasoning_tokens = getattr(response.usage.output_tokens_details, "reasoning_tokens", 0) or 0`
   - Compute exact `cost_usd` via `compute_cost_usd(...)`.
   - Replace reservation row with finalized row in SQLite.
   - Atomically append one JSON line to `traces/trace.jsonl` conforming to `schemas/trace_record.schema.json`.
3. **On API Error (`release_reservation`):**
   - Delete pending reservation row so failed calls that never billed do not permanently consume budget.

### Required Unit Tests (`tests/test_ledger.py`, `tests/test_ember_client.py`)
- Exact billing math at `199,999` vs `200,000` vs `200,001` input tokens (verifies 3x cliff).
- Exact cached discount math (`$0.004/1M` vs `$0.10/1M`).
- Concurrent 20-task asyncio stress test proving `BudgetLedger` never allows spend past `HARD_CAP_USD`.
- `EmberClient` rejects missing `reasoning.effort`, rejects `"none"`, and raises `ContextBudgetError` when preflight returns `195,001`.
