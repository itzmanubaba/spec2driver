"""Deterministic code-hygiene gates (all-code-is-slop-agent-summary.md §2 and §5).

Every rule here replaces a prose instruction with a failing check whose message says how to fix the root cause.
"""

from __future__ import annotations

import ast
import io
import shutil
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "src" / "spec2driver"
PY_TREES = (REPO / "src", REPO / "scripts", REPO / "tests")


def _py_files() -> list[Path]:
    return sorted(p for tree in PY_TREES for p in tree.rglob("*.py") if "__pycache__" not in p.parts)


def _comments(path: Path) -> list[tuple[int, str]]:
    found = []
    tokens = tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline)
    for tok in tokens:
        if tok.type != tokenize.COMMENT:
            continue
        if tok.start[0] == 1 and tok.string.startswith("#!"):
            continue
        found.append((tok.start[0], tok.string))
    return found


def test_no_comments_or_suppressions() -> None:
    offenders = [
        f"{p.relative_to(REPO)}:{line}: {text[:80]}" for p in _py_files() for line, text in _comments(p)
    ]
    assert not offenders, (
        "Comments are banned in src/, scripts/ and tests/ (they go stale and become excuses for workarounds). "
        "Instead: rename the variable/function so the code says it, encode the constraint in a type or Literal, "
        "move a public contract into the docstring, or add a test that enforces it. Suppressions "
        "(`# type: ignore`, `# noqa`, `# pragma`) are comments too: fix the type or lint error at its root.\n"
        + "\n".join(offenders)
    )


WEB_DIR = PACKAGE / "web"


def js_comment_lines(text: str) -> list[int]:
    hits: list[int] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch == "/" and text[i + 1 : i + 2] in ("/", "*"):
            hits.append(text.count("\n", 0, i) + 1)
        i += 1
    return hits


def _web_comment_offenders() -> list[str]:
    offenders = []
    for path in sorted(WEB_DIR.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(REPO)
        text = path.read_text(encoding="utf-8")
        markers = {".html": ("<!--", "/*"), ".css": ("/*",)}.get(path.suffix, ())
        for marker in markers:
            offenders += [f"{rel}:{text.count(chr(10), 0, m) + 1}: {marker}" for m in _find_all(text, marker)]
        if path.suffix == ".js":
            offenders += [f"{rel}:{line}: JS comment" for line in js_comment_lines(text)]
    return offenders


def _find_all(text: str, needle: str) -> list[int]:
    found, start = [], text.find(needle)
    while start != -1:
        found.append(start)
        start = text.find(needle, start + 1)
    return found


def test_no_comments_in_web_assets() -> None:
    offenders = _web_comment_offenders()
    assert not offenders, (
        "Comments are banned in the workbench assets too (`<!-- -->`, `/* */`, `//`). Name the element, class or "
        "function so it explains itself instead.\n" + "\n".join(offenders)
    )


def test_js_comment_scanner_ignores_strings() -> None:
    assert js_comment_lines('const a = "// @reg X"; const b = `http://x`;') == []
    assert js_comment_lines("const a = 1; // note\nlet b = 2 / 3; /* c */") == [1, 2]


LAYERS: dict[str, int] = {
    "config": 0,
    "models": 1,
    "errors": 1,
    "ledger": 2,
    "invariants": 2,
    "healer_patch": 2,
    "benchmark": 2,
    "checkpoint": 2,
    "pdf_tools": 2,
    "prompts": 2,
    "dashboard": 2,
    "ember_client": 3,
    "codegen": 3,
    "verifier": 4,
    "triage": 4,
    "extract": 5,
    "healer": 5,
    "pipeline": 6,
    "ablation": 7,
    "runner": 8,
    "webui": 9,
    "cli": 10,
}
OFFLINE_ONLY = {"codegen", "verifier", "invariants", "healer_patch", "benchmark", "pipeline", "healer"}
NETWORK = {"ember_client", "ledger"}


def _internal_imports(path: Path) -> list[tuple[int, str]]:
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("spec2driver."):
            out.append((node.lineno, node.module.split(".")[1]))
        elif isinstance(node, ast.ImportFrom) and node.module == "spec2driver":
            out.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.Import):
            out.extend(
                (node.lineno, a.name.split(".")[1]) for a in node.names if a.name.startswith("spec2driver.")
            )
    return out


def test_every_module_has_a_layer() -> None:
    modules = {p.stem for p in PACKAGE.glob("*.py") if p.stem != "__init__"}
    assert modules == set(LAYERS), (
        f"tests/test_code_hygiene.py LAYERS is out of date: missing {sorted(modules - set(LAYERS))}, "
        f"stale {sorted(set(LAYERS) - modules)}. Place each new module at the lowest layer that satisfies its imports."
    )


def test_imports_only_point_down_the_layer_stack() -> None:
    violations = []
    for path in sorted(PACKAGE.glob("*.py")):
        if path.stem == "__init__":
            continue
        for line, target in _internal_imports(path):
            if target not in LAYERS:
                continue
            if LAYERS[target] >= LAYERS[path.stem]:
                violations.append(
                    f"src/spec2driver/{path.name}:{line} imports `{target}` (layer {LAYERS[target]}) from layer "
                    f"{LAYERS[path.stem]}"
                )
    assert not violations, (
        "Imports must point strictly down the layer stack config -> models -> leaf services -> ember_client/"
        "codegen -> verifier/triage -> extract/healer -> pipeline -> ablation -> cli. Move the shared code into the "
        "lower module or pass it in as a dependency (see PipelineDeps) instead of importing upward.\n"
        + "\n".join(violations)
    )


def test_compile_and_verify_layers_never_reach_the_network() -> None:
    violations = []
    for name in sorted(OFFLINE_ONLY):
        path = PACKAGE / f"{name}.py"
        for line, target in _internal_imports(path):
            if target in NETWORK:
                violations.append(f"src/spec2driver/{path.name}:{line} imports `{target}`")
        text = path.read_text(encoding="utf-8")
        if "openai" in text or "httpx2" in text:
            violations.append(f"src/spec2driver/{path.name} references an HTTP/model client")
    assert not violations, (
        "codegen/verifier/invariants/healer/pipeline/benchmark must stay free of model and budget plumbing: they "
        "receive an EmberClient-backed callable through PipelineDeps. Inject the dependency from cli.py instead.\n"
        + "\n".join(violations)
    )


PRODUCTION_TARGET_USERS = {"test_webui.py", "test_code_hygiene.py"}


def test_fixture_crates_never_share_the_production_cargo_target() -> None:
    offenders = []
    for path in sorted((REPO / "tests").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if path.name not in PRODUCTION_TARGET_USERS and '"work" / "cargo_target"' in text:
            offenders.append(str(path.relative_to(REPO)))
    assert not offenders, (
        "Tests that build fixture crates must use work/cargo_target_tests. Cargo hashes path crates relative to "
        "their workspace, so a fixture `bme280` built into work/cargo_target gets the same artifact id as "
        "generated_crates/bme280 and cargo then runs the stale fixture binary (613 real tests reported as 620).\n"
        + "\n".join(offenders)
    )


SLEEP_ALLOWLIST = {
    ("src/spec2driver/ember_client.py", "_sleep"),
    ("scripts/fetch_datasheets.py", "sleep"),
}


def _sleep_calls(path: Path) -> list[tuple[int, str]]:
    hits = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in {"sleep", "_sleep"}:
            hits.append((node.lineno, func.attr))
        elif isinstance(func, ast.Name) and func.id in {"sleep", "_sleep"}:
            hits.append((node.lineno, func.id))
    return hits


def test_no_sleep_based_workarounds() -> None:
    offenders = []
    for path in _py_files():
        if path.parts[-2] == "tests":
            continue
        rel = str(path.relative_to(REPO))
        offenders += [f"{rel}:{line}" for line, name in _sleep_calls(path) if (rel, name) not in SLEEP_ALLOWLIST]
    assert not offenders, (
        "Sleeping to wait out a race is a symptom patch. Block on the real condition instead: a file lock "
        "(fcntl.flock), an asyncio.Event, a semaphore, or SQLite busy_timeout. Only HTTP retry backoff "
        "(EmberClient._with_retries, fetch_datasheets retry) may sleep.\n" + "\n".join(offenders)
    )


@pytest.mark.skipif(shutil.which("mypy") is None and not (Path(sys.executable).parent / "mypy").exists(),
                    reason="mypy not installed")
def test_mypy_is_clean() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "mypy", "src", "scripts"], cwd=REPO, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, (
        "mypy must report zero errors over src/ and scripts/. Fix the type at its source (Literal aliases live in "
        "spec2driver.models); never add `# type: ignore`.\n" + proc.stdout[-4000:]
    )
