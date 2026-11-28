#!/usr/bin/env python3
"""Audit traces/trace.jsonl: validate every line and report total spend vs the hard cap.

Exit codes: 0 = OK; 1 = spend >= hard cap, invalid trace line(s), or (with --require-cache-hits)
zero cache hits.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    from spec2driver.config import DEFAULT_HARD_CAP_USD, REPO_ROOT
except ImportError:  # running from a checkout without an editable install
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from spec2driver.config import DEFAULT_HARD_CAP_USD, REPO_ROOT

from pydantic import ValidationError

from spec2driver.ledger import summarize_records
from spec2driver.models import TraceRecord


def load_trace(path: Path) -> tuple[list[dict], list[str]]:
    """Return (valid records as dicts, error messages). A missing file is an empty trace."""
    records: list[dict] = []
    errors: list[str] = []
    if not path.is_file():
        return records, errors
    with path.open("r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                rec = TraceRecord.model_validate(json.loads(line))
            except (json.JSONDecodeError, ValidationError) as exc:
                errors.append(f"line {lineno}: {type(exc).__name__}: {str(exc).splitlines()[0]}")
                continue
            records.append(rec.model_dump())
    return records, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace", nargs="?", type=Path, default=REPO_ROOT / "traces" / "trace.jsonl")
    parser.add_argument("--hard-cap", type=float, default=DEFAULT_HARD_CAP_USD)
    parser.add_argument("--require-cache-hits", action="store_true", help="fail if cache_hit_pct == 0")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = parser.parse_args(argv)

    records, errors = load_trace(args.trace)
    s = summarize_records(records, args.hard_cap)
    s["trace_path"] = str(args.trace)
    s["invalid_lines"] = len(errors)

    if args.json:
        print(json.dumps(s, indent=2))
    else:
        print(f"trace:              {args.trace}{'' if args.trace.is_file() else ' (missing -> empty)'}")
        print(f"calls:              {s['calls']} (ok={s['ok_calls']}, error={s['error_calls']})")
        print(f"input_tokens:       {s['input_tokens']:,}")
        print(f"cached_tokens:      {s['cached_tokens']:,}")
        print(f"output_tokens:      {s['output_tokens']:,}")
        print(f"reasoning_tokens:   {s['reasoning_tokens']:,}")
        print(f"cache_hit_pct:      {s['cache_hit_pct']:.2f}%")
        print(f"calls_over_200k:    {s['calls_over_200k']}")
        print(f"total_cost_usd:     ${s['total_cost_usd']:.6f} / hard cap ${args.hard_cap:.2f}")
        for stage, cost in s["by_stage"].items():
            print(f"  {stage:<18}${cost:.6f}")

    status = 0
    for err in errors:
        print(f"INVALID {err}", file=sys.stderr)
    if errors:
        status = 1
    if s["total_cost_usd"] >= args.hard_cap:
        print(f"FAIL: total spend ${s['total_cost_usd']:.6f} >= hard cap ${args.hard_cap:.2f}", file=sys.stderr)
        status = 1
    if s["calls_over_200k"]:
        print(f"WARNING: {s['calls_over_200k']} call(s) exceeded 200,000 input tokens (3x billing)", file=sys.stderr)
    if args.require_cache_hits and s["cache_hit_pct"] == 0:
        print("FAIL: cache_hit_pct is 0% (--require-cache-hits)", file=sys.stderr)
        status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
