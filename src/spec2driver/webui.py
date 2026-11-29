"""`spec2driver ui` workbench server: a local Starlette app over the real artifacts, cargo, and the live pipeline.

Read endpoints serve the generated crates, datasheet pages and trace-derived spend. Work runs as jobs whose
progress streams over Server-Sent Events. Paid compiles require a one-time nonce from `/api/compile/quote` plus an
explicit `confirm: true`, only one job runs at a time, and every request must come from this localhost origin.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
import threading
import time
import tomllib
import webbrowser
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from spec2driver.benchmark import read_trace, spend_summary
from spec2driver.models import RegisterMapIR, VerifyReport
from spec2driver.runner import DEFAULT_MANIFEST, ManifestError, entry_pdf_path, load_manifest, run_demo

WEB_DIR = Path(__file__).resolve().parent / "web"
DEFAULT_PORT = 8421
CRATE_FILES = ("src/regs.rs", "src/lib.rs", "tests/bus_sim.rs", "ir.json")
NONCE_TTL_S = 300.0
KEEPALIVE_S = 15.0
PAGE_DPI = 120
TRACE_ROWS = 25

DemoRunner = Callable[..., Awaitable[Any]]


@dataclass
class Job:
    job_id: str
    kind: str
    events: list[dict[str, Any]] = field(default_factory=list)
    subscribers: list[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=list)
    done: bool = False
    task: asyncio.Task[None] | None = None

    def publish(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        for queue in self.subscribers:
            queue.put_nowait(event)

    def finish(self) -> None:
        self.done = True
        for queue in self.subscribers:
            queue.put_nowait(None)

    def subscribe(self) -> tuple[list[dict[str, Any]], asyncio.Queue[dict[str, Any] | None]]:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.subscribers.append(queue)
        return list(self.events), queue


@dataclass
class WorkbenchState:
    root: Path
    settings: Any
    port: int
    demo_runner: DemoRunner
    jobs: dict[str, Job] = field(default_factory=dict)
    nonces: dict[str, float] = field(default_factory=dict)
    active: Job | None = None

    @property
    def busy(self) -> bool:
        return self.active is not None and not self.active.done

    def issue_nonce(self) -> str:
        now = time.monotonic()
        self.nonces = {n: t for n, t in self.nonces.items() if now - t < NONCE_TTL_S}
        nonce = secrets.token_urlsafe(24)
        self.nonces[nonce] = now
        return nonce

    def redeem_nonce(self, nonce: object) -> bool:
        if not isinstance(nonce, str):
            return False
        issued = self.nonces.pop(nonce, None)
        return issued is not None and time.monotonic() - issued < NONCE_TTL_S

    def start(self, kind: str, work: Callable[[Job], Awaitable[None]]) -> Job:
        job = Job(job_id=secrets.token_hex(8), kind=kind)
        self.jobs[job.job_id] = job
        self.active = job

        async def drive() -> None:
            started = time.monotonic()
            try:
                await work(job)
            except Exception as exc:
                job.publish({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
            finally:
                job.publish({"type": "end", "elapsed_s": round(time.monotonic() - started, 2)})
                job.finish()

        job.task = asyncio.get_running_loop().create_task(drive())
        return job


def _manifest(root: Path) -> dict[str, dict[str, Any]]:
    try:
        entries = load_manifest(root / DEFAULT_MANIFEST)
    except ManifestError:
        return {}
    return {str(e["chip_id"]): e for e in entries}


def _crates_dir(state: WorkbenchState) -> Path:
    return Path(state.settings.generated_crates_dir)


def _known_chips(state: WorkbenchState) -> dict[str, Path]:
    crates = _crates_dir(state)
    if not crates.is_dir():
        return {}
    return {d.name: d for d in sorted(crates.iterdir()) if (d / "Cargo.toml").is_file() and (d / "ir.json").is_file()}


def _verify_report(state: WorkbenchState, chip_id: str) -> VerifyReport | None:
    path = Path(state.settings.work_dir) / chip_id / "verify_report.json"
    try:
        return VerifyReport.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _package_name(crate_dir: Path) -> str:
    data = tomllib.loads((crate_dir / "Cargo.toml").read_text(encoding="utf-8"))
    name = data.get("package", {}).get("name")
    if not isinstance(name, str) or not name.replace("-", "_").replace("_", "").isalnum():
        raise ValueError(f"{crate_dir.name}: Cargo.toml has no valid package name")
    return name


def _budget(state: WorkbenchState) -> dict[str, Any]:
    cap = float(state.settings.hard_cap_usd)
    summary = spend_summary(read_trace(Path(state.settings.trace_jsonl)), cap)
    return {**summary.model_dump(), "remaining_usd": round(max(0.0, cap - summary.total_cost_usd), 6)}


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _state(request: Request) -> WorkbenchState:
    state: WorkbenchState = request.app.state.workbench
    return state


def _chip_or_none(request: Request) -> tuple[str, Path] | None:
    chip_id = str(request.path_params["chip_id"])
    crate = _known_chips(_state(request)).get(chip_id)
    return (chip_id, crate) if crate is not None else None


async def index(request: Request) -> Response:
    return FileResponse(WEB_DIR / "index.html", media_type="text/html")


async def api_chips(request: Request) -> Response:
    state = _state(request)
    manifest = _manifest(state.root)
    rows = []
    for chip_id, crate in _known_chips(state).items():
        entry = manifest.get(chip_id, {})
        report = _verify_report(state, chip_id)
        ir = RegisterMapIR.model_validate_json((crate / "ir.json").read_text(encoding="utf-8"))
        rows.append({
            "chip_id": chip_id,
            "part_number": ir.part_number,
            "vendor": ir.vendor,
            "protocol": ir.bus.protocol,
            "tier": entry.get("tier"),
            "demo": entry.get("demo") is True,
            "registers": len(ir.registers),
            "page_count": entry.get("page_count"),
            "pdf_available": entry_pdf_path(state.root, entry).is_file() if entry else False,
            "gate1a": report.gate1a_pass if report else None,
            "gate1b": report.gate1b_pass if report else None,
            "gate2": report.gate2_pass if report else None,
            "healed_on_attempt": report.healed_on_attempt if report else None,
        })
    return JSONResponse({"chips": rows})


async def api_chip_files(request: Request) -> Response:
    found = _chip_or_none(request)
    if found is None:
        return _error(404, "unknown chip")
    chip_id, crate = found
    files = {rel: (crate / rel).read_text(encoding="utf-8") for rel in CRATE_FILES if (crate / rel).is_file()}
    ir = RegisterMapIR.model_validate_json(files["ir.json"])
    registers = [
        {"name": r.name, "address": r.address, "access": r.access, "source_page": r.source_page,
         "fields": len(r.fields)}
        for r in sorted(ir.registers, key=lambda r: r.address_int)
    ]
    pages = sorted({r.source_page for r in ir.registers})
    return JSONResponse({"chip_id": chip_id, "files": files, "registers": registers, "source_pages": pages})


@lru_cache(maxsize=64)
def _render_page(pdf_path: str, page: int, mtime_ns: int) -> bytes:
    from spec2driver.pdf_tools import render_page_png_bytes

    return render_page_png_bytes(Path(pdf_path), page, dpi=PAGE_DPI, grayscale=False)


async def api_chip_page(request: Request) -> Response:
    found = _chip_or_none(request)
    if found is None:
        return _error(404, "unknown chip")
    chip_id, _crate = found
    state = _state(request)
    entry = _manifest(state.root).get(chip_id)
    if entry is None:
        return _error(404, "chip is not in the manifest")
    pdf = entry_pdf_path(state.root, entry)
    if not pdf.is_file():
        return _error(404, f"datasheet PDF not present locally; run: python scripts/fetch_datasheets.py --chips {chip_id}")
    page = int(request.path_params["page"])
    total = int(entry.get("page_count") or 0)
    if not 1 <= page <= total:
        return _error(404, f"page {page} is outside 1..{total}")
    png = await asyncio.to_thread(_render_page, str(pdf), page, pdf.stat().st_mtime_ns)
    return Response(png, media_type="image/png", headers={"Cache-Control": "max-age=3600"})


async def api_budget(request: Request) -> Response:
    return JSONResponse(_budget(_state(request)))


async def api_benchmark(request: Request) -> Response:
    state = _state(request)
    report_path = state.root / "traces" / "benchmark_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else None
    rows = [
        {k: r.model_dump()[k] for k in ("timestamp_utc", "chip_id", "stage", "reasoning_effort", "input_tokens",
                                       "cached_tokens", "output_tokens", "cost_usd", "latency_ms", "status")}
        for r in read_trace(Path(state.settings.trace_jsonl))[-TRACE_ROWS:]
    ]
    return JSONResponse({"report": report, "recent_trace": rows})


async def _stream_cargo(job: Job, args: list[str]) -> None:
    job.publish({"type": "log", "line": "$ cargo " + " ".join(args)})
    proc = await asyncio.create_subprocess_exec(
        "cargo", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    passed = failed = 0
    if proc.stdout is None:
        raise RuntimeError("cargo stdout pipe was not created")
    async for raw in proc.stdout:
        line = raw.decode("utf-8", errors="replace").rstrip()
        job.publish({"type": "log", "line": line})
        words = line.split()
        if line.startswith("test result:") and "passed;" in words and "failed;" in words:
            passed += int(words[words.index("passed;") - 1])
            failed += int(words[words.index("failed;") - 1])
    code = await proc.wait()
    job.publish({"type": "cargo_summary", "passed": passed, "failed": failed, "exit_code": code})


async def api_cargo_job(request: Request) -> Response:
    state = _state(request)
    if state.busy:
        return _error(409, "another job is running")
    body = await _json_body(request)
    scope = body.get("scope")
    manifest_path = str(_crates_dir(state) / "Cargo.toml")
    base = ["test", "--manifest-path", manifest_path, "--target-dir", str(state.settings.cargo_target_dir)]
    if scope == "all":
        args = [*base, "--workspace"]
    elif scope == "chip":
        crate = _known_chips(state).get(str(body.get("chip_id")))
        if crate is None:
            return _error(404, "unknown chip")
        args = [*base, "-p", _package_name(crate)]
    else:
        return _error(400, "scope must be 'chip' or 'all'")
    job = state.start("cargo", lambda j: _stream_cargo(j, args))
    return JSONResponse({"job_id": job.job_id}, status_code=202)


async def api_compile_quote(request: Request) -> Response:
    state = _state(request)
    manifest = _manifest(state.root)
    return JSONResponse({
        "nonce": state.issue_nonce(),
        "nonce_ttl_s": NONCE_TTL_S,
        "has_api_key": bool(state.settings.has_api_key),
        "model": state.settings.model,
        "demo_chips": sorted(c for c, e in manifest.items() if e.get("demo") is True),
        "budget": _budget(state),
    })


def _event_payload(event: Any, summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "stage",
        "chip_id": event.chip_id, "stage": event.stage, "effort": event.effort,
        "pages_kept": event.pages_kept, "pages_total": event.pages_total,
        "gate1a": event.gate1a, "gate1b": event.gate1b, "gate2": event.gate2,
        "retries": event.retries, "cost_usd": round(float(event.cost_usd), 6), "error": event.error,
        "spend_usd": summary.get("total_cost_usd"), "cache_hit_pct": summary.get("cache_hit_pct"),
        "calls": summary.get("calls"),
    }


async def api_compile(request: Request) -> Response:
    state = _state(request)
    body = await _json_body(request)
    if body.get("confirm") is not True:
        return _error(428, "paid compile requires an explicit confirm: true")
    if state.busy:
        return _error(409, "another job is running")
    if not state.settings.has_api_key:
        return _error(412, "MODEL_API_KEY (or MUSE_API_KEY) is not set in <repo>/.env")
    if not state.redeem_nonce(body.get("nonce")):
        return _error(403, "missing, expired or already-used nonce; request /api/compile/quote first")
    inject_fault = body.get("inject_fault") is True
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()

    async def work(job: Job) -> None:
        job.publish({"type": "log", "line": "live demo compile" + (" + fault self-heal" if inject_fault else "")})

        def on_event(event: Any, summary: dict[str, Any]) -> None:
            payload = _event_payload(event, summary)
            if threading.get_ident() == loop_thread:
                job.publish(payload)
            else:
                loop.call_soon_threadsafe(job.publish, payload)

        result = await state.demo_runner(state.settings, state.root, inject_fault=inject_fault, on_event=on_event,
                                         force=True)
        outcomes = list(result.outcomes)
        job.publish({
            "type": "compile_summary",
            "passed": sum(1 for o in outcomes if o.passed),
            "healed": sum(1 for o in outcomes if o.passed and o.healed_on_attempt is not None),
            "failed": sum(1 for o in outcomes if not o.passed),
            "spend_usd": result.summary.get("total_cost_usd"),
        })

    job = state.start("compile", work)
    return JSONResponse({"job_id": job.job_id}, status_code=202)


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, separators=(',', ':'))}\n\n"


async def api_job_events(request: Request) -> Response:
    job = _state(request).jobs.get(str(request.path_params["job_id"]))
    if job is None:
        return _error(404, "unknown job")
    backlog, queue = job.subscribe()
    finished = job.done

    async def stream() -> AsyncIterator[str]:
        try:
            for event in backlog:
                yield _sse(event)
            if finished:
                return
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_S)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    return
                yield _sse(item)
        finally:
            if queue in job.subscribers:
                job.subscribers.remove(queue)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


class LocalOriginGuard:
    """Reject requests whose Host or Origin is not this localhost workbench, and any POST without a matching
    Origin. This blocks DNS rebinding and cross-site POSTs to the endpoints that can spend money."""

    def __init__(self, app: ASGIApp, port: int) -> None:
        self.app = app
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{h}" for h in self.hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        refusal = None
        if headers.get("host") not in self.hosts:
            refusal = "workbench only answers on its localhost address"
        elif origin is not None and origin not in self.origins:
            refusal = "cross-origin request refused"
        elif scope["method"] == "POST" and origin is None:
            refusal = "POST requires the workbench Origin header"
        if refusal is None:
            await self.app(scope, receive, send)
            return
        await _error(403, refusal)(scope, receive, send)


def create_app(root: Path, settings: Any, *, port: int = DEFAULT_PORT, demo_runner: DemoRunner = run_demo) -> Starlette:
    routes = [
        Route("/", index),
        Route("/api/chips", api_chips),
        Route("/api/chips/{chip_id}/files", api_chip_files),
        Route("/api/chips/{chip_id}/page/{page:int}", api_chip_page),
        Route("/api/budget", api_budget),
        Route("/api/benchmark", api_benchmark),
        Route("/api/jobs/cargo", api_cargo_job, methods=["POST"]),
        Route("/api/compile/quote", api_compile_quote),
        Route("/api/compile", api_compile, methods=["POST"]),
        Route("/api/jobs/{job_id}/events", api_job_events),
        Mount("/static", StaticFiles(directory=WEB_DIR), name="static"),
    ]
    app = Starlette(routes=routes, middleware=[Middleware(LocalOriginGuard, port=port)])
    app.state.workbench = WorkbenchState(root=Path(root), settings=settings, port=port, demo_runner=demo_runner)
    return app


class _WorkbenchServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, *, open_url: str | None) -> None:
        super().__init__(config)
        self.open_url = open_url

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started and self.open_url is not None:
            webbrowser.open(self.open_url)


def serve(root: Path, settings: Any, *, port: int = DEFAULT_PORT, open_browser: bool = True) -> None:
    url = f"http://127.0.0.1:{port}/"
    config = uvicorn.Config(create_app(root, settings, port=port), host="127.0.0.1", port=port, log_level="warning")
    _WorkbenchServer(config, open_url=url if open_browser else None).run()
