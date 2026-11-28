"""Gate 1a / 1b / 2 verifier (spec 05 §2).

    Gate 1a  invariants.check_ir(ir)                       (stop early on failure, no cargo)
    codegen  codegen.generate_crate(ir, crate_dir)
    Gate 1b  cargo build --lib   --message-format=json     (the real `no_std` library build)
             cargo test  --lib   --message-format=json     (regs.rs bitfield unit tests)
    Gate 2   cargo test  --test bus_sim --message-format=json  (embedded-hal-mock bus simulation)

Compiler errors AND warnings are failures (generated crates must be warning-free). Every non-zero
cargo exit yields at least one failure, even when nothing structured could be parsed (manifest,
workspace, resolution and network errors only appear as plain stderr text). Failures are mapped
back to `register_name` / `source_page` via `// @reg`, `// @chip_id`, `// @init`, `// @step`
markers the templates place in the generated sources, falling back to identifier matching.

The verification flow is written once as a generator that yields cargo argument lists; `verify_chip`
drives it with blocking `subprocess.run`, `averify_chip` with asyncio subprocesses.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

from spec2driver import codegen
from spec2driver.config import load_settings
from spec2driver.invariants import check_ir
from spec2driver.models import RegisterMapIR, VerificationFailure, VerifyReport

CARGO_TIMEOUT_S = 600.0
STDERR_TAIL_LINES = 40

_NETWORK_ERROR = re.compile(
    r"failed to (download|query replaced source|get .* as a dependency|load source)|"
    r"Unable to update registry|spurious network error|Couldn't resolve host|"
    r"failed to fetch|network failure",
    re.IGNORECASE,
)
_SUMMARY_MESSAGE = re.compile(
    r"^(aborting due to|\d+ warnings? emitted|warning: \d+ warnings?|"
    r"for more information about this error|some errors have detailed explanations)",
    re.IGNORECASE,
)
_TEST_FAILED = re.compile(r"^test (\S+) \.\.\. FAILED\s*$")
_SECTION = re.compile(r"^---- (\S+) stdout ----\s*$")
_PANIC_AT = re.compile(r"panicked at ([^\s:]+(?:\.rs)):(\d+):(\d+)")
_GENERATED_FILES = ("src/lib.rs", "src/regs.rs", "tests/bus_sim.rs")
# Backtrace frames of the generated crate are printed relative to the package (`at ./src/lib.rs:12:5`).
_OUR_FRAME = re.compile(r"(?:^|\s)(?:\./)?((?:tests/bus_sim|src/lib|src/regs)\.rs):(\d+)", re.MULTILINE)
_MARKER = re.compile(r"//\s*@(reg|chip_id|init|step|none)\b\s*([^\s:]*)")


@dataclass
class CargoResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    duration_s: float = 0.0


# --------------------------------------------------------------------------- environment


def _cargo_bin() -> str:
    return shutil.which("cargo") or "cargo"


def _cargo_env(cargo_target_dir: Path | None) -> dict[str, str]:
    target = Path(cargo_target_dir) if cargo_target_dir is not None else load_settings().cargo_target_dir
    target.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["CARGO_TARGET_DIR"] = str(target)
    env["CARGO_TERM_COLOR"] = "never"
    # Backtraces let panics raised inside embedded-hal-mock be traced to the generated test line.
    env["RUST_BACKTRACE"] = "1"
    return env


def _needs_offline_retry(res: CargoResult) -> bool:
    return (
        res.returncode != 0
        and not res.timed_out
        and "--offline" not in res.args
        and bool(_NETWORK_ERROR.search(res.stderr))
    )


def _run_sync(args: list[str], env: dict[str, str], timeout: float) -> CargoResult:
    start = time.monotonic()
    try:
        proc = subprocess.run(
            [_cargo_bin(), *args],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return CargoResult(args, -1, out, err, timed_out=True, duration_s=time.monotonic() - start)
    except FileNotFoundError as exc:
        return CargoResult(args, -1, "", f"cargo not found: {exc}", duration_s=time.monotonic() - start)
    return CargoResult(args, proc.returncode, proc.stdout, proc.stderr, duration_s=time.monotonic() - start)


async def _run_async(args: list[str], env: dict[str, str], timeout: float) -> CargoResult:
    start = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            _cargo_bin(), *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError as exc:
        return CargoResult(args, -1, "", f"cargo not found: {exc}", duration_s=time.monotonic() - start)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return CargoResult(args, -1, "", "", timed_out=True, duration_s=time.monotonic() - start)
    return CargoResult(
        args,
        proc.returncode if proc.returncode is not None else -1,
        out.decode("utf-8", "replace"),
        err.decode("utf-8", "replace"),
        duration_s=time.monotonic() - start,
    )


def run_cargo(args: list[str], env: dict[str, str], timeout: float = CARGO_TIMEOUT_S) -> CargoResult:
    res = _run_sync(args, env, timeout)
    if _needs_offline_retry(res):
        res = _run_sync([*args, "--offline"], env, timeout)
    return res


async def arun_cargo(args: list[str], env: dict[str, str], timeout: float = CARGO_TIMEOUT_S) -> CargoResult:
    res = await _run_async(args, env, timeout)
    if _needs_offline_retry(res):
        res = await _run_async([*args, "--offline"], env, timeout)
    return res


# --------------------------------------------------------------------------- failure mapping


class _Locator:
    """Maps generated-source locations / identifiers back to IR registers and datasheet pages."""

    def __init__(self, ir: RegisterMapIR, crate_dir: Path) -> None:
        self.ir = ir
        self.crate_dir = crate_dir
        self.ctx = codegen.build_context(ir)
        self.pages = {r.name: r.source_page for r in ir.registers}
        self._lines: dict[str, list[str]] = {}
        self.test_fn_to_reg = {r["test_fn"]: r["name"] for r in self.ctx["registers"]}
        idents: list[tuple[re.Pattern[str], str]] = []
        for r in self.ctx["registers"]:
            for ident in {r["snake"], r["pascal"], r["bits_struct"], r["name"]}:
                idents.append((re.compile(rf"\b{re.escape(ident)}\b"), r["name"]))
        # Longer identifiers first so `CtrlMeasBits` wins over `Ctrl`.
        self.idents = sorted(idents, key=lambda p: -len(p[0].pattern))

    def chip_id_loc(self) -> tuple[str | None, int | None]:
        cid = self.ctx["chip_id_check"]
        if cid is None:
            return None, None
        return cid["register"], cid["source_page"]

    def step_loc(self, index: int | None) -> tuple[str | None, int | None]:
        steps = self.ctx["init_steps"]
        if not steps:
            return None, None
        step = steps[index] if index is not None and 0 <= index < len(steps) else steps[0]
        return step["register"], step["source_page"]

    def reg_loc(self, name: str | None) -> tuple[str | None, int | None]:
        if name is None:
            return None, None
        return name, self.pages.get(name)

    def _file_lines(self, rel: str) -> list[str]:
        if rel not in self._lines:
            path = self.crate_dir / rel
            try:
                self._lines[rel] = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            except OSError:
                self._lines[rel] = []
        return self._lines[rel]

    def from_span(self, file_name: str, line: int) -> tuple[str | None, int | None] | None:
        """Nearest preceding marker in a generated file (None when the file is not ours)."""
        rel = file_name.replace("\\", "/")
        crate = str(self.crate_dir).replace("\\", "/").rstrip("/") + "/"
        rel = rel.removeprefix(crate).removeprefix("./")
        if rel not in _GENERATED_FILES:
            return None
        lines = self._file_lines(rel)
        if not lines:
            return None
        for text in reversed(lines[: max(0, min(line, len(lines)))]):
            m = _MARKER.search(text)
            if not m:
                continue
            kind, arg = m.group(1), m.group(2)
            if kind == "reg":
                return self.reg_loc(arg if arg in self.pages else None)
            if kind == "chip_id":
                return self.chip_id_loc()
            if kind == "step":
                return self.step_loc(int(arg) if arg.isdigit() else None)
            if kind == "init":
                return self.step_loc(None)
            return None, None
        return None, None

    def from_text(self, text: str) -> tuple[str | None, int | None]:
        for pattern, name in self.idents:
            if pattern.search(text):
                return self.reg_loc(name)
        return None, None


def _stderr_tail(text: str, n: int = STDERR_TAIL_LINES) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


def _compiler_failures(
    res: CargoResult, gate: str, loc: _Locator, seen: set[tuple[str, ...]]
) -> tuple[list[VerificationFailure], bool]:
    """Parse `compiler-message` JSON lines. Returns (failures, had_errors)."""
    out: list[VerificationFailure] = []
    had_errors = False
    for raw in res.stdout.splitlines():
        if not raw.startswith("{"):
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if obj.get("reason") != "compiler-message":
            continue
        msg = obj.get("message") or {}
        level = str(msg.get("level", ""))
        if not (level.startswith("error") or level == "warning"):
            continue
        text = str(msg.get("message", ""))
        spans = msg.get("spans") or []
        if not spans and _SUMMARY_MESSAGE.match(text):
            continue
        if level.startswith("error"):
            had_errors = True
        primary = next((s for s in spans if s.get("is_primary")), spans[0] if spans else None)
        file_name = str(primary.get("file_name", "")) if primary else ""
        line = int(primary.get("line_start", 0)) if primary else 0
        key = (level, text, file_name, str(line))
        if key in seen:
            continue
        seen.add(key)
        mapped = loc.from_span(file_name, line) if primary else None
        if not mapped or mapped == (None, None):
            mapped = loc.from_text(text + " " + " ".join(str(s.get("text", "")) for s in spans))
        rendered = str(msg.get("rendered") or text).strip()
        where = f" at {file_name}:{line}" if primary else ""
        out.append(
            VerificationFailure(
                gate=gate,  # type: ignore[arg-type]
                register_name=mapped[0],
                source_page=mapped[1],
                error_text=f"[rustc {level}]{where}: {rendered}",
            )
        )
    return out, had_errors


def _test_failures(res: CargoResult, gate: str, loc: _Locator) -> list[VerificationFailure]:
    """Parse libtest output for FAILED tests and their panic messages."""
    lines = res.stdout.splitlines()
    failed: list[str] = []
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for text in lines:
        m = _TEST_FAILED.match(text)
        if m:
            failed.append(m.group(1))
            continue
        s = _SECTION.match(text)
        if s:
            current = s.group(1)
            sections[current] = []
            continue
        if current is not None:
            if text.startswith("failures:") or text.startswith("test result:") or text.startswith("---- "):
                current = None
            else:
                sections[current].append(text)
    out: list[VerificationFailure] = []
    for name in dict.fromkeys(failed):
        body = "\n".join(sections.get(name, [])).strip()
        register: str | None = None
        page: int | None = None
        short = name.split("::")[-1]
        panic = _PANIC_AT.search(body)
        mapped = loc.from_span(panic.group(1), int(panic.group(2))) if panic else None
        if not mapped or mapped == (None, None):
            for frame in _OUR_FRAME.finditer(body):
                mapped = loc.from_span(frame.group(1), int(frame.group(2)))
                if mapped and mapped != (None, None):
                    break
        if mapped and mapped != (None, None):
            register, page = mapped
        elif short == "test_chip_id_handshake":
            register, page = loc.chip_id_loc()
        elif short == "test_init_sequence":
            register, page = loc.step_loc(None)
        elif short in loc.test_fn_to_reg:
            register, page = loc.reg_loc(loc.test_fn_to_reg[short])
        else:
            register, page = loc.from_text(body)
        out.append(
            VerificationFailure(
                gate=gate,  # type: ignore[arg-type]
                register_name=register,
                source_page=page,
                error_text=f"[test failed] {name}: {body[:2000] if body else '(no panic output captured)'}",
            )
        )
    return out


def _analyze(
    res: CargoResult, gate: str, loc: _Locator, seen: set[tuple[str, ...]], *, tests: bool
) -> tuple[list[VerificationFailure], bool]:
    """All failures of one cargo invocation. Returns (failures, had_compile_errors)."""
    cmd = "cargo " + " ".join(res.args)
    if res.timed_out:
        return [
            VerificationFailure(
                gate=gate,  # type: ignore[arg-type]
                error_text=f"[timeout] `{cmd}` exceeded {CARGO_TIMEOUT_S:.0f}s\n{_stderr_tail(res.stderr)}",
            )
        ], True
    failures, had_errors = _compiler_failures(res, gate, loc, seen)
    if tests:
        failures.extend(_test_failures(res, gate, loc))
    if res.returncode != 0 and not any(not f.error_text.startswith("[rustc warning]") for f in failures):
        failures.append(
            VerificationFailure(
                gate=gate,  # type: ignore[arg-type]
                error_text=f"[cargo exit {res.returncode}] `{cmd}`\n{_stderr_tail(res.stderr)}",
            )
        )
        had_errors = had_errors or not tests
    return failures, had_errors


# --------------------------------------------------------------------------- the verification flow


def _verify_flow(
    chip_id: str, ir: RegisterMapIR, crate_dir: Path
) -> Generator[list[str], CargoResult, VerifyReport]:
    gate1a = check_ir(ir)
    if gate1a:
        return VerifyReport(chip_id=chip_id, gate1a_pass=False, gate1b_pass=False, gate2_pass=False, failures=gate1a)

    crate_dir = Path(crate_dir).resolve()
    codegen.generate_crate(ir, crate_dir)
    manifest = str(crate_dir / "Cargo.toml")
    loc = _Locator(ir, crate_dir)
    seen: set[tuple[str, ...]] = set()
    fmt = "--message-format=json"

    res = yield ["build", "--manifest-path", manifest, "--lib", fmt]
    build_fail, build_errors = _analyze(res, "gate1b", loc, seen, tests=False)
    if build_errors:
        return VerifyReport(
            chip_id=chip_id, gate1a_pass=True, gate1b_pass=False, gate2_pass=False, failures=build_fail
        )
    res = yield ["test", "--manifest-path", manifest, "--lib", fmt]
    unit_fail, _ = _analyze(res, "gate1b", loc, seen, tests=True)
    gate1b = build_fail + unit_fail

    res = yield ["test", "--manifest-path", manifest, "--test", "bus_sim", fmt]
    gate2, _ = _analyze(res, "gate2", loc, seen, tests=True)
    # Library diagnostics replayed during the bus_sim build were already counted under Gate 1b.
    return VerifyReport(
        chip_id=chip_id,
        gate1a_pass=True,
        gate1b_pass=not gate1b,
        gate2_pass=not gate2,
        failures=gate1b + gate2,
    )


def verify_chip(
    chip_id: str, ir: RegisterMapIR, crate_dir: Path, *, cargo_target_dir: Path | None = None
) -> VerifyReport:
    """Gate 1a -> codegen -> Gate 1b -> Gate 2 (blocking)."""
    flow = _verify_flow(chip_id, ir, Path(crate_dir))
    try:
        args = next(flow)
    except StopIteration as stop:
        return stop.value  # type: ignore[no-any-return]
    env = _cargo_env(cargo_target_dir)
    while True:
        try:
            args = flow.send(run_cargo(args, env))
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]


async def averify_chip(
    chip_id: str,
    ir: RegisterMapIR,
    crate_dir: Path,
    *,
    cargo_target_dir: Path | None = None,
    semaphore: asyncio.Semaphore | None = None,
) -> VerifyReport:
    """Async `verify_chip`: cargo runs as asyncio subprocesses, optionally bounded by `semaphore`
    (held for the whole cargo phase of this chip; Gate 1a and codegen run outside it)."""
    flow = _verify_flow(chip_id, ir, Path(crate_dir))
    try:
        args = next(flow)
    except StopIteration as stop:
        return stop.value  # type: ignore[no-any-return]
    env = _cargo_env(cargo_target_dir)

    async def drive(first: list[str]) -> VerifyReport:
        current = first
        while True:
            result = await arun_cargo(current, env)
            try:
                current = flow.send(result)
            except StopIteration as stop:
                return stop.value  # type: ignore[no-any-return]

    if semaphore is None:
        return await drive(args)
    async with semaphore:
        return await drive(args)
