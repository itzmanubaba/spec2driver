"""Deterministic architecture checks for the budget guardrails (AGENTS.md §1, spec 01).

Crossing $10.00 of real Meta Model API spend disqualifies the entry, so the invariants that keep spend under the
$8.50 local hard cap are enforced here *statically* (AST / source scans over ``src/`` and ``scripts/``) in addition
to the behavioural unit tests. Everything here is offline and fast: no network, no API key, no ``.env`` reads.

Known real violations are marked ``xfail(strict=True)`` (see docs/BUDGET_SAFETY_REVIEW.md) so that fixing the
source flips them to XPASS -> failure, forcing the marker to be removed.
"""

from __future__ import annotations

import ast
import inspect
import math
import typing
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "spec2driver"
SCRIPTS = REPO / "scripts"
EMBER_CLIENT = SRC / "ember_client.py"
LEDGER = SRC / "ledger.py"
CONFIG = SRC / "config.py"
PROMPTS = SRC / "prompts.py"

ALLOWED_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
FORBIDDEN_KWARGS = {
    "temperature", "stop", "logit_bias", "logprobs", "truncation", "prompt_cache_retention", "previous_response_id",
}
STATIC_PREFIX_BUILDERS = ("build_triage_prefix", "build_extraction_prefix", "build_repair_prefix")
NONDETERMINISTIC_MODULES = {"datetime", "time", "uuid", "random", "secrets", "os"}


@dataclass(frozen=True)
class Source:
    path: Path
    text: str
    tree: ast.Module

    @property
    def rel(self) -> str:
        return str(self.path.relative_to(REPO))

    def at(self, node: ast.AST) -> str:
        return f"{self.rel}:{getattr(node, 'lineno', '?')}"


def _sources() -> list[Source]:
    files = sorted(SRC.rglob("*.py")) + sorted(SCRIPTS.rglob("*.py"))
    out = []
    for p in files:
        if "__pycache__" in p.parts:
            continue
        text = p.read_text(encoding="utf-8")
        out.append(Source(p, text, ast.parse(text, filename=str(p))))
    return out


SOURCES = _sources()


def _source(path: Path) -> Source:
    return next(s for s in SOURCES if s.path == path)


def _calls(tree: ast.AST) -> Iterator[ast.Call]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            yield node


def _callee_name(call: ast.Call) -> str | None:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _module_str_constants(tree: ast.Module) -> dict[str, str]:
    consts: dict[str, str] = {}
    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for t in targets:
                if isinstance(t, ast.Name):
                    consts[t.id] = value.value
    return consts


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def test_sources_discovered() -> None:
    rels = {s.rel for s in SOURCES}
    assert "src/spec2driver/ember_client.py" in rels and "src/spec2driver/ledger.py" in rels
    assert any(r.startswith("scripts/") for r in rels)


# --------------------------------------------------------------------------- 1. single network choke point


def test_only_ember_client_imports_openai() -> None:
    bad = []
    for s in SOURCES:
        if s.path == EMBER_CLIENT:
            continue
        for node in ast.walk(s.tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            names += [a.name for a in getattr(node, "names", [])] if isinstance(node, ast.ImportFrom) else []
            if any(n == "openai" or n.startswith("openai.") for n in names):
                bad.append(s.at(node))
        if "importlib" in s.text and "openai" in s.text:
            for c in _calls(s.tree):
                if _callee_name(c) in {"import_module", "__import__"} and "openai" in ast.unparse(c):
                    bad.append(s.at(c))
    assert not bad, (
        "only src/spec2driver/ember_client.py may import `openai` (all Meta Model API traffic must pass through "
        f"EmberClient -> BudgetLedger). Offending imports: {bad}"
    )


def test_only_ember_client_calls_responses_create() -> None:
    bad = []
    found_in_client = 0
    for s in SOURCES:
        for c in _calls(s.tree):
            f = c.func
            if (
                isinstance(f, ast.Attribute)
                and f.attr == "create"
                and isinstance(f.value, ast.Attribute)
                and f.value.attr == "responses"
            ):
                if s.path == EMBER_CLIENT:
                    found_in_client += 1
                else:
                    bad.append(s.at(c))
    assert not bad, (
        f"`.responses.create(...)` called outside ember_client.py at {bad}; route the call through "
        "EmberClient.create_response so the pre-flight count and BudgetLedger reservation run first"
    )
    assert found_in_client == 1, f"expected exactly one responses.create call in ember_client.py, got {found_in_client}"


def test_only_ember_client_references_api_endpoint() -> None:
    """`api.meta.ai` / `/responses` strings live only in ember_client.py.

    Single documented exception: the ``BASE_URL`` constant in config.py (spec 01 puts the base URL in
    configuration; it is only *consumed* by ember_client via ``Settings.base_url``).
    """
    bad = []
    for s in SOURCES:
        if s.path == EMBER_CLIENT:
            continue
        allowed: set[int] = set()
        if s.path == CONFIG:
            for node in s.tree.body:
                if (
                    isinstance(node, ast.Assign)
                    and [ast.unparse(t) for t in node.targets] == ["BASE_URL"]
                    and isinstance(node.value, ast.Constant)
                ):
                    allowed.add(id(node.value))
        for node in ast.walk(s.tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in allowed:
                v = node.value
                if "api.meta.ai" in v or "/responses" in v:
                    bad.append(f"{s.at(node)} {v[:60]!r}")
    assert not bad, f"Meta Model API endpoint strings referenced outside ember_client.py: {bad}"


def test_base_url_constant_only_consumed_via_settings() -> None:
    bad = []
    for s in SOURCES:
        if s.path in {CONFIG, EMBER_CLIENT}:
            continue
        for node in ast.walk(s.tree):
            hit = (
                (isinstance(node, ast.Name) and node.id == "BASE_URL")
                or (isinstance(node, ast.Attribute) and node.attr in {"BASE_URL", "base_url"})
                or (isinstance(node, ast.ImportFrom) and any(a.name == "BASE_URL" for a in node.names))
            )
            if hit:
                bad.append(s.at(node))
    assert not bad, f"base URL used outside config.py/ember_client.py: {bad}"


# --------------------------------------------------------------------------- 2. explicit effort + stage


def _stage_values() -> set[str]:
    from spec2driver.models import Stage

    return set(typing.get_args(Stage))


def _create_response_calls() -> list[tuple[Source, ast.Call]]:
    return [(s, c) for s in SOURCES if s.path.is_relative_to(SRC) for c in _calls(s.tree)
            if _callee_name(c) == "create_response"]


def test_create_response_call_sites_exist() -> None:
    files = {s.path.name for s, _ in _create_response_calls()}
    assert {"triage.py", "extract.py", "healer.py", "cli.py"} <= files, files


_CR_CALLS = _create_response_calls()


@pytest.mark.parametrize(("src", "call"), _CR_CALLS, ids=[s.at(c) for s, c in _CR_CALLS])
def test_create_response_has_literal_effort_and_stage(src: Source, call: ast.Call) -> None:
    consts = _module_str_constants(src.tree)
    kw = {k.arg: k.value for k in call.keywords if k.arg is not None}
    loc = src.at(call)
    assert not call.args, f"{loc}: create_response must be called with keyword arguments only"
    assert all(k.arg is not None for k in call.keywords), (
        f"{loc}: create_response(**kwargs) hides effort/stage from review; pass effort=/stage= explicitly"
    )

    def resolve(node: ast.expr | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return consts.get(node.id)
        return None

    assert "effort" in kw, (
        f"{loc}: create_response(...) without effort= — omitting reasoning.effort silently bills at 'max'. "
        f"Pass a literal from {sorted(ALLOWED_EFFORTS)}"
    )
    effort = resolve(kw["effort"])
    assert effort in ALLOWED_EFFORTS, (
        f"{loc}: effort={ast.unparse(kw['effort'])} must be a string literal or module-level str constant in "
        f"{sorted(ALLOWED_EFFORTS)} (got {effort!r})"
    )
    stages = _stage_values()
    assert "stage" in kw, f"{loc}: create_response(...) without stage= (needed for ledger/trace attribution)"
    stage = resolve(kw["stage"])
    assert stage in stages, (
        f"{loc}: stage={ast.unparse(kw['stage'])} must be a string literal in the TraceRecord Stage enum "
        f"{sorted(stages)} (got {stage!r})"
    )


def test_pipeline_stage_effort_map_is_valid() -> None:
    from spec2driver.pipeline import STAGE_EFFORT

    assert {v for v in STAGE_EFFORT.values() if v is not None} <= ALLOWED_EFFORTS


# --------------------------------------------------------------------------- 3. forbidden parameters


def test_no_forbidden_keyword_arguments_anywhere() -> None:
    bad = []
    for s in SOURCES:
        for c in _calls(s.tree):
            for k in c.keywords:
                if k.arg in FORBIDDEN_KWARGS:
                    bad.append(f"{s.at(c)} {k.arg}=")
                elif k.arg is None and isinstance(k.value, ast.Dict):  # **{"temperature": ...}
                    for key in k.value.keys:
                        if isinstance(key, ast.Constant) and key.value in FORBIDDEN_KWARGS:
                            bad.append(f"{s.at(c)} **{{{key.value!r}: ...}}")
        for node in ast.walk(s.tree):
            # kwargs["temperature"] = ... on a dict that is later splatted
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if (
                        isinstance(t, ast.Subscript)
                        and isinstance(t.slice, ast.Constant)
                        and t.slice.value in FORBIDDEN_KWARGS
                    ):
                        bad.append(f"{s.at(node)} [{t.slice.value!r}] = ...")
    assert not bad, (
        "muse-ember-1.0 rejects / mis-bills these parameters (spec 01): never pass "
        f"{sorted(FORBIDDEN_KWARGS)}. Offenders: {bad}"
    )


def test_ember_client_create_kwargs_allowlist_excludes_forbidden() -> None:
    from spec2driver import ember_client

    assert not (ember_client.ALLOWED_CREATE_KWARGS & FORBIDDEN_KWARGS)
    assert FORBIDDEN_KWARGS <= ember_client.FORBIDDEN_CREATE_KWARGS


# --------------------------------------------------------------------------- 4. static, cacheable prefixes


def _module_functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def _transitive_local_funcs(tree: ast.Module, roots: tuple[str, ...]) -> dict[str, ast.FunctionDef]:
    funcs = _module_functions(tree)
    seen: dict[str, ast.FunctionDef] = {}
    stack = list(roots)
    while stack:
        name = stack.pop()
        if name in seen or name not in funcs:
            continue
        seen[name] = funcs[name]
        for node in ast.walk(funcs[name]):
            if isinstance(node, ast.Name) and node.id in funcs:
                stack.append(node.id)
    return seen


@pytest.mark.parametrize("name", STATIC_PREFIX_BUILDERS)
def test_static_prefix_builder_takes_no_parameters(name: str) -> None:
    from spec2driver import prompts

    fn = getattr(prompts, name)
    params = inspect.signature(fn).parameters
    assert not params, f"prompts.{name} must take zero parameters (cache prefix must be static); got {list(params)}"
    node = _module_functions(_source(PROMPTS).tree)[name]
    a = node.args
    assert not (a.args or a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg), f"prompts.py:{node.lineno}"


@pytest.mark.parametrize("name", STATIC_PREFIX_BUILDERS)
def test_static_prefix_builder_is_deterministic(name: str) -> None:
    from spec2driver import prompts

    fn = getattr(prompts, name)
    raw = getattr(fn, "__wrapped__", fn)  # bypass functools.cache to really build twice
    first, second = raw(), raw()
    assert first == second and fn() == first, f"prompts.{name} output differs between calls"
    text_fns = [n for n in dir(prompts) if n.endswith("_prefix_text")]
    for tname in text_fns:
        t = getattr(prompts, tname)
        tw = getattr(t, "__wrapped__", t)
        assert tw() == tw(), f"prompts.{tname} output differs between calls"


def test_static_prefix_sources_use_no_clock_or_randomness() -> None:
    src = _source(PROMPTS)
    funcs = _transitive_local_funcs(src.tree, STATIC_PREFIX_BUILDERS)
    assert {"triage_prefix_text", "extraction_prefix_text", "repair_prefix_text"} <= set(funcs), sorted(funcs)
    bad = []
    for fname, node in funcs.items():
        for sub in ast.walk(node):
            ident = None
            if isinstance(sub, ast.Name):
                ident = sub.id
            elif isinstance(sub, ast.Attribute):
                ident = sub.attr
            if ident in NONDETERMINISTIC_MODULES | {"now", "utcnow", "today", "uuid4", "uuid1", "time_ns", "getenv",
                                                    "environ"}:
                bad.append(f"prompts.py:{sub.lineno} ({fname}) uses {ident}")
    for node in ast.walk(src.tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            mods = [a.name.split(".")[0] for a in node.names] if isinstance(node, ast.Import) else [
                (node.module or "").split(".")[0]]
            hit = set(mods) & (NONDETERMINISTIC_MODULES - {"os"})
            if hit:
                bad.append(f"prompts.py:{node.lineno} imports {sorted(hit)}")
    assert not bad, (
        "static prompt prefixes must be byte-identical across runs (prompt-cache hits are part of the budget "
        f"plan); remove clock/uuid/random/env usage: {bad}"
    )


def test_static_prefix_schema_helper_is_pure_file_read() -> None:
    """`load_schema_text` (models.py, used by the prefixes) must not mix in clocks or randomness either."""
    src = _source(SRC / "models.py")
    funcs = _transitive_local_funcs(src.tree, ("load_schema_text",))
    for fname, node in funcs.items():
        for sub in ast.walk(node):
            ident = sub.id if isinstance(sub, ast.Name) else sub.attr if isinstance(sub, ast.Attribute) else None
            assert ident not in {"datetime", "time", "uuid", "random", "now", "uuid4"}, (
                f"models.py:{sub.lineno} ({fname}) uses {ident}"
            )


# --------------------------------------------------------------------------- 5. config reads only <root>/.env


def test_config_has_no_dotenv_search() -> None:
    src = _source(CONFIG)
    docstrings = _docstring_nodes(src.tree)
    bad = []
    for node in ast.walk(src.tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            mods = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) else [])
            if any(m and "dotenv" in m for m in mods):
                bad.append(f"config.py:{node.lineno} imports dotenv")
        if isinstance(node, ast.Name | ast.Attribute):
            ident = node.id if isinstance(node, ast.Name) else node.attr
            if ident in {"find_dotenv", "load_dotenv", "dotenv_values", "walk", "glob", "rglob", "home",
                         "expanduser", "cwd", "getcwd"}:
                bad.append(f"config.py:{node.lineno} uses {ident}")
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and node.value.endswith(".env")
            and node.value != ".env"
        ):
                bad.append(f"config.py:{node.lineno} env file {node.value!r}")
    assert not bad, f"config must read secrets only from os.environ and <root>/.env (no search): {bad}"


def test_load_settings_reads_only_root_dotenv_ast() -> None:
    src = _source(CONFIG)
    funcs = _transitive_local_funcs(src.tree, ("load_settings",))
    bad = []
    env_reads = []
    for fname, node in funcs.items():
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute) and sub.attr in {"parent", "parents"}:
                bad.append(f"config.py:{sub.lineno} ({fname}) walks to .{sub.attr}")
            if isinstance(sub, ast.Call):
                name = _callee_name(sub)
                if name in {"open", "read_bytes"}:
                    bad.append(f"config.py:{sub.lineno} ({fname}) calls {name}")
                if name == "read_text" and fname != "parse_env_file":
                    bad.append(f"config.py:{sub.lineno} ({fname}) calls read_text")
                if name == "parse_env_file":
                    env_reads.append(ast.unparse(sub))
    assert not bad, f"load_settings must not read other files / walk parents: {bad}"
    assert env_reads == ["parse_env_file(root / '.env')"], (
        f"load_settings must read exactly `<root>/.env`; parse_env_file calls found: {env_reads}"
    )


def test_load_settings_ignores_parent_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec2driver import config

    parent = tmp_path / "outer"
    root = parent / "repo"
    root.mkdir(parents=True)
    (parent / ".env").write_text("MODEL_API_KEY=parent-should-not-be-read\nSPEC2DRIVER_HARD_CAP_USD=1.0\n")
    for var in ("MODEL_API_KEY", "MUSE_API_KEY", "SPEC2DRIVER_HARD_CAP_USD", "SPEC2DRIVER_INGEST_MODE",
                "CARGO_TARGET_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(root)
    read: list[Path] = []
    real_read_text = Path.read_text

    def spy(self: Path, *a: object, **k: object) -> str:
        read.append(self)
        return real_read_text(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", spy)
    s = config.load_settings(root)
    assert s.model_api_key is None
    assert s.hard_cap_usd == config.DEFAULT_HARD_CAP_USD
    assert all(p == root / ".env" for p in read), read


# --------------------------------------------------------------------------- 6. single trace writer


_WRITE_CALLEES = {"write_text", "write_bytes", "atomic_write_json", "write_model", "dump", "unlink", "rename",
                  "replace", "rmtree", "truncate"}
_TRACE_ALLOWED_CONSUMERS = {"BudgetLedger", "read_trace", "load_trace_records", "load_trace", "is_file", "str",
                            "Path", "print"}


def _mentions_trace(node: ast.AST) -> bool:
    text = ast.unparse(node)
    return "trace.jsonl" in text or "trace_jsonl" in text or "trace_path" in text


def _is_write_open(call: ast.Call) -> bool:
    name = _callee_name(call)
    if name == "open":
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) and call.func.value.id == "os":
            flags = ast.unparse(call.args[1]) if len(call.args) > 1 else ""
            return any(f in flags for f in ("O_WRONLY", "O_RDWR", "O_APPEND", "O_CREAT", "O_TRUNC"))
        mode_nodes = [k.value for k in call.keywords if k.arg == "mode"]
        # builtin open(path, mode) vs Path.open(mode)
        positional = call.args[1:2] if isinstance(call.func, ast.Name) else call.args[0:1]
        for m in mode_nodes + positional:
            if isinstance(m, ast.Constant) and isinstance(m.value, str) and set(m.value) & set("wax+"):
                return True
            if not isinstance(m, ast.Constant):
                return True  # dynamic mode: treat as a write
    return False


def test_only_ledger_writes_trace_jsonl() -> None:
    bad = []
    for s in SOURCES:
        if s.path == LEDGER:
            continue
        for c in _calls(s.tree):
            name = _callee_name(c)
            target_nodes = [*c.args, *(k.value for k in c.keywords)]
            if isinstance(c.func, ast.Attribute):
                target_nodes.append(c.func.value)
            if (_is_write_open(c) or name in _WRITE_CALLEES) and any(_mentions_trace(n) for n in target_nodes):
                bad.append(f"{s.at(c)} {ast.unparse(c)[:80]}")
            # settings.trace_jsonl may only be handed to the ledger or to read-only loaders
            for arg in target_nodes:
                if (
                    isinstance(arg, ast.Attribute)
                    and arg.attr == "trace_jsonl"
                    and arg is not c.func
                    and name not in _TRACE_ALLOWED_CONSUMERS
                ):
                        bad.append(f"{s.at(c)} passes trace_jsonl to {name}()")
    assert not bad, (
        "traces/trace.jsonl is the append-only hackathon artifact; only ledger.BudgetLedger may write it "
        f"(inside its SQLite transaction). Offenders: {bad}"
    )


def test_trace_readers_are_read_only() -> None:
    readers = {"read_trace", "load_trace_records", "load_trace"}
    bad = []
    for s in SOURCES:
        for fn in ast.walk(s.tree):
            if isinstance(fn, ast.FunctionDef) and fn.name in readers:
                for c in _calls(fn):
                    if _is_write_open(c) or _callee_name(c) in _WRITE_CALLEES:
                        bad.append(f"{s.at(c)} ({fn.name})")
    assert not bad, f"trace loaders must never write: {bad}"


def test_ledger_writes_trace_append_only() -> None:
    src = _source(LEDGER)
    opens = [c for c in _calls(src.tree) if _is_write_open(c)]
    assert len(opens) == 1, [src.at(c) for c in opens]
    flags = ast.unparse(opens[0].args[1])
    assert "O_APPEND" in flags and "O_TRUNC" not in flags, f"{src.at(opens[0])}: trace must be opened O_APPEND"


# --------------------------------------------------------------------------- 7. hard cap


def test_default_hard_cap_is_at_most_850() -> None:
    from spec2driver import config

    assert config.DEFAULT_HARD_CAP_USD <= 8.50
    assert config.DEFAULT_HARD_CAP_USD < config.DISQUALIFICATION_LIMIT_USD
    assert config.REPAIR_BUDGET_CAP_USD <= config.DEFAULT_HARD_CAP_USD
    assert config.ABLATION_BUDGET_CAP_USD <= config.DEFAULT_HARD_CAP_USD


def test_hard_cap_literal_in_source() -> None:
    node = next(
        n for n in _source(CONFIG).tree.body
        if isinstance(n, ast.Assign) and [ast.unparse(t) for t in n.targets] == ["DEFAULT_HARD_CAP_USD"]
    )
    assert isinstance(node.value, ast.Constant) and float(node.value.value) <= 8.50, (
        f"config.py:{node.lineno}: DEFAULT_HARD_CAP_USD must be a literal <= 8.50"
    )


@pytest.mark.parametrize("cap", [8.51, 9.0, 10.0, 1e9, math.inf])
def test_budget_ledger_refuses_caps_above_default(tmp_path: Path, cap: float) -> None:
    from spec2driver.ledger import BudgetLedger

    with pytest.raises(ValueError):
        BudgetLedger(tmp_path / "ledger.db", tmp_path / "trace.jsonl", cap)


@pytest.mark.parametrize("cap", [0.0, -1.0])
def test_budget_ledger_refuses_non_positive_caps(tmp_path: Path, cap: float) -> None:
    from spec2driver.ledger import BudgetLedger

    with pytest.raises(ValueError):
        BudgetLedger(tmp_path / "ledger.db", tmp_path / "trace.jsonl", cap)


def test_budget_ledger_accepts_default_cap(tmp_path: Path) -> None:
    from spec2driver.config import DEFAULT_HARD_CAP_USD
    from spec2driver.ledger import BudgetLedger

    assert BudgetLedger(tmp_path / "ledger.db", tmp_path / "trace.jsonl").hard_cap_usd == DEFAULT_HARD_CAP_USD


@pytest.mark.xfail(strict=True, reason="REVIEW C2: NaN cap passes `> 8.50` and `<= 0` checks (ledger.py:166-169) "
                   "and disables reserve_budget (all NaN comparisons are False)")
def test_budget_ledger_refuses_nan_cap(tmp_path: Path) -> None:
    from spec2driver.ledger import BudgetLedger

    with pytest.raises(ValueError):
        BudgetLedger(tmp_path / "ledger.db", tmp_path / "trace.jsonl", math.nan)


@pytest.mark.parametrize("raw", ["8.51", "10", "inf"])
def test_load_settings_refuses_env_cap_above_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      raw: str) -> None:
    from spec2driver import config

    monkeypatch.setenv("SPEC2DRIVER_HARD_CAP_USD", raw)
    with pytest.raises(ValueError):
        config.load_settings(tmp_path)


@pytest.mark.xfail(strict=True, reason="REVIEW C2: SPEC2DRIVER_HARD_CAP_USD=nan is accepted by config.py:123-125")
def test_load_settings_refuses_nan_env_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec2driver import config

    monkeypatch.setenv("SPEC2DRIVER_HARD_CAP_USD", "nan")
    with pytest.raises(ValueError):
        config.load_settings(tmp_path)


def test_every_budget_ledger_construction_uses_settings_cap() -> None:
    """No source constructs a BudgetLedger with a hand-written cap (only settings.hard_cap_usd or the default)."""
    bad = []
    for s in SOURCES:
        for c in _calls(s.tree):
            if _callee_name(c) != "BudgetLedger" or s.path == LEDGER:
                continue
            caps = c.args[2:3] + [k.value for k in c.keywords if k.arg == "hard_cap_usd"]
            for cap in caps:
                if not (isinstance(cap, ast.Attribute) and cap.attr == "hard_cap_usd"):
                    bad.append(f"{s.at(c)} cap={ast.unparse(cap)}")
    assert not bad, f"BudgetLedger must be built with settings.hard_cap_usd: {bad}"
