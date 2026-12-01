"""Gates 1a / 1b / 2 — static invariants, `cargo test --lib`, `cargo test --test bus_sim` (Spec 05 §2).

Cargo runs against a staging copy of the crate (`<work>/verify/<chip_id>`) so a half-written root workspace in
`generated_crates/` can never make cargo refuse to build a crate that is not (yet) a listed member.
Failures are mapped back to `register_name` + `source_page` so the Stage 4 healer can crop the right pages.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from spec2driver import codegen, invariants
from spec2driver.config import REPO_ROOT
from spec2driver.models import RegisterMapIR, VerificationFailure, VerifyReport

CARGO_TIMEOUT_S = 900
_NETWORK_ERR = re.compile(
    r"(Could not resolve host|failed to download|failed to get `|network failure|spurious network)", re.I
)
_TEST_LINE = re.compile(r"^test (\S+) \.\.\. (ok|FAILED|ignored)", re.M)
_PANIC_BLOCK = re.compile(r"^---- (\S+) stdout ----\n(.*?)(?=^---- |\nfailures:\n|\Z)", re.M | re.S)
MAX_ERROR_CHARS = 1200


@dataclass
class CargoResult:
    returncode: int
    stdout: str
    stderr: str


def _stage_dir(chip_id: str, cargo_target_dir: Path | None) -> Path:
    base = cargo_target_dir.parent if cargo_target_dir is not None else REPO_ROOT / "work"
    return base / "verify" / chip_id


def run_cargo(args: list[str], *, manifest: Path, cargo_target_dir: Path | None) -> CargoResult:
    """Run `cargo <args> --manifest-path <manifest>`; retries once with `--offline` on network errors."""
    env = dict(os.environ)
    if cargo_target_dir is not None:
        env["CARGO_TARGET_DIR"] = str(cargo_target_dir)
    env.setdefault("CARGO_TERM_COLOR", "never")
    cmd = ["cargo", *args, "--manifest-path", str(manifest)]
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=CARGO_TIMEOUT_S, check=False)
    if proc.returncode != 0 and _NETWORK_ERR.search(proc.stderr) and "--offline" not in args:
        proc = subprocess.run(
            [*cmd, "--offline"], capture_output=True, text=True, env=env, timeout=CARGO_TIMEOUT_S, check=False
        )
    return CargoResult(proc.returncode, proc.stdout, proc.stderr)


# --------------------------------------------------------------------------- failure mapping


def _register_lookup(ir: RegisterMapIR) -> list[tuple[re.Pattern[str], str, int]]:
    """Patterns that identify a register in generated Rust (module, method, struct names)."""
    ctx = codegen.build_context(ir)
    out = []
    for r in ctx["registers"]:
        names = {r["module"], r["module_plain"], r["struct"], r["pascal"]}
        pat = re.compile(
            r"\b(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")\b"
        )
        out.append((pat, r["name"], r["source_page"]))
    return out


def _locate(text: str, lookup: list[tuple[re.Pattern[str], str, int]]) -> tuple[str | None, int | None]:
    for pat, name, page in lookup:
        if pat.search(text):
            return name, page
    return None, None


def _trim(text: str) -> str:
    text = text.strip()
    return text if len(text) <= MAX_ERROR_CHARS else text[:MAX_ERROR_CHARS] + " …"


def parse_compiler_errors(stdout: str) -> list[str]:
    """Rendered `error`-level diagnostics from `cargo --message-format=json` output."""
    errors = []
    for line in stdout.splitlines():
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("reason") != "compiler-message":
            continue
        diag = msg.get("message") or {}
        if diag.get("level") in ("error", "error: internal compiler error"):
            errors.append(diag.get("rendered") or diag.get("message") or "compiler error")
    return errors


def parse_test_failures(output: str) -> dict[str, str]:
    """{test_name: panic text} for every FAILED test in libtest output."""
    failed = {name: "" for name, status in _TEST_LINE.findall(output) if status == "FAILED"}
    for name, body in _PANIC_BLOCK.findall(output):
        if name in failed:
            failed[name] = body.strip()
    return failed


def _map_test(
    test: str, ir: RegisterMapIR, lookup: list[tuple[re.Pattern[str], str, int]]
) -> tuple[str | None, int | None]:
    short = test.rsplit("::", 1)[-1]
    if short == "test_chip_id_handshake" and ir.chip_id_check is not None:
        reg = ir.register_by_address(ir.chip_id_check.register_address)
        return (reg.name if reg else None), ir.chip_id_check.source_page
    if short == "test_init_sequence" and ir.init_sequence:
        return None, ir.init_sequence[0].source_page
    for prefix in ("test_rw_register_roundtrip_", "test_"):
        if short.startswith(prefix):
            stem = short[len(prefix) :].removesuffix("_bitfields")
            for reg in ir.registers:
                if reg.name.lower() == stem:
                    return reg.name, reg.source_page
    return _locate(short, lookup)


def _cargo_failures(
    gate: Literal["gate1b", "gate2"], res: CargoResult, ir: RegisterMapIR, lookup: list[tuple[re.Pattern[str], str, int]]
) -> list[VerificationFailure]:
    out: list[VerificationFailure] = []
    for err in parse_compiler_errors(res.stdout):
        name, page = _locate(err, lookup)
        out.append(
            VerificationFailure(gate="gate1b", register_name=name, source_page=page, error_text=_trim(err))
        )
    if out:
        return out
    for test, panic in parse_test_failures(res.stdout + "\n" + res.stderr).items():
        name, page = _map_test(test, ir, lookup)
        text = f"{test} failed" + (f": {panic}" if panic else "")
        out.append(
            VerificationFailure(gate=gate, register_name=name, source_page=page, error_text=_trim(text))
        )
    if not out:
        tail = "\n".join((res.stderr or res.stdout).strip().splitlines()[-25:])
        out.append(VerificationFailure(gate=gate, error_text=_trim(f"cargo exited {res.returncode}: {tail}")))
    return out


# --------------------------------------------------------------------------- public API


def verify_chip(
    chip_id: str, ir: RegisterMapIR, crate_dir: Path, *, cargo_target_dir: Path | None = None
) -> VerifyReport:
    """Run Gate 1a -> codegen -> Gate 1b -> Gate 2 and return a structured report."""
    g1a = invariants.check_ir(ir)
    if g1a:
        return VerifyReport(
            chip_id=chip_id, gate1a_pass=False, gate1b_pass=False, gate2_pass=False, failures=g1a
        )

    codegen.generate_crate(ir, crate_dir)
    stage = _stage_dir(chip_id, cargo_target_dir)
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(crate_dir, stage, ignore=shutil.ignore_patterns("target", "ir.json", "Cargo.lock"))
    manifest = stage / "Cargo.toml"
    lookup = _register_lookup(ir)

    lib = run_cargo(
        ["test", "--lib", "--message-format=json"], manifest=manifest, cargo_target_dir=cargo_target_dir
    )
    if lib.returncode != 0:
        return VerifyReport(
            chip_id=chip_id,
            gate1a_pass=True,
            gate1b_pass=False,
            gate2_pass=False,
            failures=_cargo_failures("gate1b", lib, ir, lookup),
        )

    sim = run_cargo(["test", "--test", "bus_sim"], manifest=manifest, cargo_target_dir=cargo_target_dir)
    if sim.returncode != 0:
        return VerifyReport(
            chip_id=chip_id,
            gate1a_pass=True,
            gate1b_pass=True,
            gate2_pass=False,
            failures=_cargo_failures("gate2", sim, ir, lookup),
        )
    return VerifyReport(chip_id=chip_id, gate1a_pass=True, gate1b_pass=True, gate2_pass=True)


async def averify_chip(
    chip_id: str, ir: RegisterMapIR, crate_dir: Path, *, cargo_target_dir: Path | None = None
) -> VerifyReport:
    """Async wrapper (cargo runs in a worker thread so the event loop stays responsive)."""
    return await asyncio.to_thread(verify_chip, chip_id, ir, crate_dir, cargo_target_dir=cargo_target_dir)
