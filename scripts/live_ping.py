"""Wave 1 live connectivity check (~$0.001). Every call goes through EmberClient + BudgetLedger.

(a) free pre-flight count with a `text` schema, (b) one structured `minimal` call, (c) two sequential calls
sharing the real extraction prefix to confirm automatic prompt caching (`cached_tokens > 0` on the 2nd).
"""

from __future__ import annotations

import asyncio
import json
import sys

from spec2driver.config import load_settings
from spec2driver.ember_client import EmberClient
from spec2driver.ledger import BudgetLedger
from spec2driver.models import load_schema
from spec2driver.prompts import build_extraction_prefix, build_triage_prefix


def _user(text: str) -> dict:
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


async def main() -> int:
    settings = load_settings()
    if not settings.has_api_key:
        print("MODEL_API_KEY / MUSE_API_KEY missing in .env", file=sys.stderr)
        return 2
    ledger = BudgetLedger(settings.ledger_db, settings.trace_jsonl, settings.hard_cap_usd)
    client = EmberClient(settings, ledger)
    triage_schema = load_schema("TriageWindowResult")
    fmt = {"format": {"type": "json_schema", "name": "TriageWindowResult", "schema": triage_schema, "strict": False}}
    try:
        msgs = [build_triage_prefix(), _user("Page 1: (text-only connectivity probe) Cover page, ordering info.")]
        n = await client.count_input_tokens(input=msgs, text=fmt)
        print(f"(a) preflight input_tokens with text schema: {n}")

        r = await client.create_response(
            chip_id="smoke", stage="smoke", effort="minimal", input=msgs, schema_name="TriageWindowResult",
            json_schema=triage_schema, max_output_tokens=1024, pages=[1], ingest_mode="text",
        )
        u = r.usage
        print(f"(b) ok call_id={r.call_id} in={u.input_tokens} cached={u.cached_tokens} out={u.output_tokens} "
              f"reasoning={u.reasoning_tokens} cost=${r.cost_usd:.6f} parsed={json.dumps(r.parsed)[:200]}")

        for i in (1, 2):
            rr = await client.create_response(
                chip_id="smoke", stage="smoke", effort="minimal",
                input=[build_extraction_prefix(), _user(f"Cache probe {i}: reply with an empty JSON object {{}}.")],
                max_output_tokens=256, pages=[1], ingest_mode="text",
            )
            print(f"(c{i}) in={rr.usage.input_tokens} cached={rr.usage.cached_tokens} out={rr.usage.output_tokens} "
                  f"cost=${rr.cost_usd:.6f}")
        s = ledger.summary()
        print(f"ledger: calls={s['calls']} spent=${s['total_cost_usd']:.6f} reserved=${s['reserved_usd']:.6f}")
    finally:
        await client.aclose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
