"""Runtime configuration.

Secrets are read ONLY from the process environment or `<repo>/.env`. There is deliberately no
parent-directory search for `.env` files.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(os.environ.get("SPEC2DRIVER_ROOT", Path(__file__).resolve().parents[2]))

MODEL_ID = "muse-ember-1.0"
BASE_URL = "https://api.meta.ai/v1"
DEFAULT_HARD_CAP_USD = 8.50
DISQUALIFICATION_LIMIT_USD = 10.00
PREFLIGHT_MAX_INPUT_TOKENS = 195_000
LONG_CONTEXT_THRESHOLD = 200_000
REPAIR_BUDGET_CAP_USD = 1.50
ABLATION_BUDGET_CAP_USD = 1.50

ALLOWED_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})

MAX_OUTPUT_TOKENS = {
    "smoke": 4096,
    "triage": 4096,
    "extract": 16384,
    "repair": 24576,
    "ablation_baseline": 32768,
}

PLACEHOLDER_KEYS = frozenset({"", "your_meta_model_api_key_here", "changeme", "placeholder"})


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _lookup(name: str, env_file: dict[str, str], default: str) -> str:
    if name in os.environ:
        return os.environ[name]
    return env_file.get(name, default)


@dataclass(frozen=True)
class Settings:
    repo_root: Path
    model_api_key: str | None
    hard_cap_usd: float
    ingest_mode: str
    cargo_target_dir: Path
    model: str = MODEL_ID
    base_url: str = BASE_URL
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def has_api_key(self) -> bool:
        return self.model_api_key is not None

    @property
    def traces_dir(self) -> Path:
        return self.repo_root / "traces"

    @property
    def ledger_db(self) -> Path:
        return self.traces_dir / "ledger.db"

    @property
    def trace_jsonl(self) -> Path:
        return self.traces_dir / "trace.jsonl"

    @property
    def work_dir(self) -> Path:
        return self.repo_root / "work"

    @property
    def generated_crates_dir(self) -> Path:
        return self.repo_root / "generated_crates"

    @property
    def failed_crates_dir(self) -> Path:
        return self.repo_root / "generated_crates_failed"

    @property
    def ground_truth_dir(self) -> Path:
        return self.repo_root / "ground_truth"

    @property
    def schemas_dir(self) -> Path:
        return self.repo_root / "schemas"

    @property
    def templates_dir(self) -> Path:
        return self.repo_root / "templates"

    @property
    def datasheets_dir(self) -> Path:
        return self.repo_root / "datasheets"


def load_settings(repo_root: Path | None = None) -> Settings:
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    env_file = parse_env_file(root / ".env")
    key = _lookup("MODEL_API_KEY", env_file, "").strip()
    if key.lower() in PLACEHOLDER_KEYS:
        key = _lookup("MUSE_API_KEY", env_file, "").strip()
    api_key = None if key.lower() in PLACEHOLDER_KEYS else key
    hard_cap = float(_lookup("SPEC2DRIVER_HARD_CAP_USD", env_file, str(DEFAULT_HARD_CAP_USD)))
    if not math.isfinite(hard_cap) or not 0 < hard_cap <= DEFAULT_HARD_CAP_USD:
        raise ValueError(f"SPEC2DRIVER_HARD_CAP_USD={hard_cap} exceeds the ${DEFAULT_HARD_CAP_USD:.2f} safety cap")
    ingest_mode = _lookup("SPEC2DRIVER_INGEST_MODE", env_file, "png").strip().lower()
    if ingest_mode not in {"pdf", "png"}:
        raise ValueError(f"SPEC2DRIVER_INGEST_MODE must be 'pdf' or 'png', got {ingest_mode!r}")
    cargo_target = Path(_lookup("CARGO_TARGET_DIR", env_file, "work/cargo_target"))
    if not cargo_target.is_absolute():
        cargo_target = root / cargo_target
    return Settings(
        repo_root=root,
        model_api_key=api_key,
        hard_cap_usd=hard_cap,
        ingest_mode=ingest_mode,
        cargo_target_dir=cargo_target,
    )
