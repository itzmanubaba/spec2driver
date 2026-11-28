#!/usr/bin/env python3
"""Cross-check ``ground_truth/<chip>.json`` against crate-derived references.

For every ground-truth register map that has a matching
``ground_truth/crate_refs/<chip>.json`` (extracted from an established
open-source Rust driver crate), report:

* register addresses present in GT but not in the crate (split into addresses
  the crate never touches vs. addresses only covered by a crate burst read),
* register addresses present in the crate but not in GT,
* chip-id register / expected-value mismatches,
* I2C address mismatches.

This is a report, not a gate: it always exits 0. Pass ``--json`` for
machine-readable output. Pure offline file comparison; no network or API use.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GT_DIR = REPO_ROOT / "ground_truth"


def _int(value: str | None) -> int | None:
    if value is None:
        return None
    return int(str(value), 16)


def _hex(value: int) -> str:
    return f"0x{value:02X}"


def _crate_chip_id(ref: dict[str, Any]) -> tuple[int | None, int | None]:
    check = ref.get("chip_id_check")
    if check is None and isinstance(ref.get("chip_id"), dict):
        check = ref["chip_id"]
    if not check:
        return None, None
    return _int(check.get("register")), _int(check.get("value"))


def _crate_sources(ref: dict[str, Any]) -> list[dict[str, Any]]:
    return [ref, *ref.get("supplementary_crates", [])]


def crate_addresses(ref: dict[str, Any]) -> tuple[set[int], set[int]]:
    """Return (explicit register addresses, addresses covered only by multi-byte reads)."""
    explicit: set[int] = set()
    spans: set[int] = set()
    for src in _crate_sources(ref):
        for reg in src.get("registers", []):
            base = int(reg["address"], 16)
            explicit.add(base)
            length = int(reg.get("length", 1) or 1)
            spans.update(range(base + 1, base + length))
    return explicit, spans - explicit


def compare(gt: dict[str, Any], ref: dict[str, Any]) -> dict[str, Any]:
    gt_addrs = {int(r["address"], 16) for r in gt.get("registers", [])}
    crate_explicit, crate_spans = crate_addresses(ref)

    gt_only = gt_addrs - crate_explicit
    result: dict[str, Any] = {
        "chip_id": gt.get("chip_id"),
        "crate": f"{ref.get('crate')} {ref.get('version')}",
        "gt_register_count": len(gt_addrs),
        "crate_register_count": len(crate_explicit),
        "common": len(gt_addrs & crate_explicit),
        "gt_only": [_hex(a) for a in sorted(gt_only - crate_spans)],
        "gt_only_covered_by_crate_burst": [_hex(a) for a in sorted(gt_only & crate_spans)],
        "crate_only": [_hex(a) for a in sorted(crate_explicit - gt_addrs)],
    }

    gt_check = gt.get("chip_id_check") or None
    gt_reg = _int(gt_check["register_address"]) if gt_check else None
    gt_val = _int(gt_check["expected_value"]) if gt_check else None
    cr_reg, cr_val = _crate_chip_id(ref)
    mismatch = None
    if (gt_reg, gt_val) != (cr_reg, cr_val):
        mismatch = {
            "gt": None if gt_reg is None else {"register": _hex(gt_reg), "value": _hex(gt_val or 0)},
            "crate": None if cr_reg is None else {"register": _hex(cr_reg), "value": _hex(cr_val or 0)},
        }
    result["chip_id_mismatch"] = mismatch

    gt_i2c = {int(a, 16) for a in gt.get("bus", {}).get("i2c_addresses", [])}
    cr_i2c = {int(a, 16) for src in _crate_sources(ref) for a in src.get("i2c_addresses", [])}
    result["i2c_gt_only"] = [_hex(a) for a in sorted(gt_i2c - cr_i2c)]
    result["i2c_crate_only"] = [_hex(a) for a in sorted(cr_i2c - gt_i2c)]
    return result


def crosscheck_directory(gt_dir: Path) -> list[dict[str, Any]]:
    refs_dir = gt_dir / "crate_refs"
    results = []
    for gt_path in sorted(gt_dir.glob("*.json")):
        ref_path = refs_dir / gt_path.name
        if not ref_path.is_file():
            continue
        try:
            gt = json.loads(gt_path.read_text())
            ref = json.loads(ref_path.read_text())
            results.append(compare(gt, ref))
        except (ValueError, KeyError, TypeError) as exc:
            results.append({"chip_id": gt_path.stem, "error": f"{type(exc).__name__}: {exc}"})
    return results


def _fmt(items: list[str]) -> str:
    return ", ".join(items) if items else "-"


def render_text(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No ground_truth/<chip>.json files with matching crate_refs/<chip>.json found."
    lines = []
    header = f"{'chip':<10} {'crate':<20} {'GT':>4} {'crate':>5} {'both':>4}  chip-id  i2c"
    lines.append(header)
    lines.append("-" * len(header))
    for r in results:
        if "error" in r:
            lines.append(f"{r['chip_id']:<10} ERROR {r['error']}")
            continue
        cid = "ok" if r["chip_id_mismatch"] is None else "DIFF"
        i2c = "ok" if not (r["i2c_gt_only"] or r["i2c_crate_only"]) else "DIFF"
        lines.append(
            f"{r['chip_id']:<10} {r['crate']:<20} {r['gt_register_count']:>4} "
            f"{r['crate_register_count']:>5} {r['common']:>4}  {cid:<7}  {i2c}"
        )
    for r in results:
        if "error" in r:
            continue
        lines.append("")
        lines.append(f"== {r['chip_id']} ({r['crate']})")
        lines.append(f"  in GT, not in crate        : {_fmt(r['gt_only'])}")
        lines.append(f"  in GT, crate burst only    : {_fmt(r['gt_only_covered_by_crate_burst'])}")
        lines.append(f"  in crate, not in GT        : {_fmt(r['crate_only'])}")
        if r["chip_id_mismatch"] is not None:
            lines.append(f"  chip-id mismatch           : GT={r['chip_id_mismatch']['gt']} "
                         f"crate={r['chip_id_mismatch']['crate']}")
        lines.append(f"  i2c in GT, not in crate    : {_fmt(r['i2c_gt_only'])}")
        lines.append(f"  i2c in crate, not in GT    : {_fmt(r['i2c_crate_only'])}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gt-dir", type=Path, default=DEFAULT_GT_DIR, help="ground_truth directory")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)

    results = crosscheck_directory(args.gt_dir)
    if args.json:
        print(json.dumps({"results": results}, indent=2))
    else:
        print(render_text(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
