#!/usr/bin/env python3
"""Delete `demo_output/` (demo crates + demo checkpoints) for a clean `spec2driver run --demo` take.

Never touches the full-run artifacts: `generated_crates/`, `generated_crates_failed/`, `work/`,
`traces/trace.jsonl`, `traces/ledger.db`.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

DEMO_DIR_NAME = "demo_output"


def _default_root() -> Path:
    try:
        from spec2driver.config import REPO_ROOT
    except ImportError:  # running from a checkout without an editable install
        return Path(__file__).resolve().parents[1]
    return REPO_ROOT


def demo_targets(repo_root: Path) -> list[Path]:
    """Paths `reset_demo` would delete (only ever `<root>/demo_output`)."""
    root = Path(repo_root).resolve()
    target = root / DEMO_DIR_NAME
    if not (target.exists() or target.is_symlink()):
        return []
    return [target]


def reset_demo(repo_root: Path, dry_run: bool = False) -> list[Path]:
    """Delete `<repo_root>/demo_output` and return the deleted (or, with dry_run, would-be-deleted) paths."""
    targets = demo_targets(repo_root)
    if dry_run:
        return targets
    for target in targets:
        if target.is_symlink() or target.is_file():
            target.unlink()  # never follow a symlink out of the repo
        else:
            shutil.rmtree(target)
    return targets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=None, help="repo root (default: spec2driver REPO_ROOT)")
    parser.add_argument("--dry-run", action="store_true", help="list what would be deleted, delete nothing")
    args = parser.parse_args(argv)
    root = args.root or _default_root()
    paths = reset_demo(root, dry_run=args.dry_run)
    verb = "would delete" if args.dry_run else "deleted"
    if not paths:
        print(f"nothing to delete ({root / DEMO_DIR_NAME} does not exist)")
    for p in paths:
        print(f"{verb}: {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
