"""Workbench (`spec2driver ui`) gates: pure-white surfaces, read endpoints, origin and paid-compile guards, and a
real cargo stream. No test here can reach the model: the demo runner is a fake and sockets are blocked."""

from __future__ import annotations

import asyncio
import io
import json
import re
import shutil
import socket
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx2
import pymupdf
import pytest

from spec2driver.benchmark import read_trace
from spec2driver.config import Settings
from spec2driver.webui import WEB_DIR, create_app

REPO = Path(__file__).resolve().parents[1]
PORT = 8421
BASE = f"http://127.0.0.1:{PORT}"
ORIGIN = {"Origin": BASE}
ALLOWED_BACKGROUNDS = {"#ffffff", "#fff", "white", "transparent"}
BACKGROUND_PROPS = {"background", "background-color"}


def _settings(key: str | None = None) -> Settings:
    return Settings(repo_root=REPO, model_api_key=key, hard_cap_usd=8.50, ingest_mode="png",
                    cargo_target_dir=REPO / "work" / "cargo_target")


def _client(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


def _declarations(css: str) -> list[tuple[str, str]]:
    out = []
    for block in css.replace("}", "{").split("{"):
        for decl in block.split(";"):
            prop, sep, value = decl.partition(":")
            if sep and "\n" not in prop.strip() and prop.strip():
                out.append((prop.strip().lower(), value.strip().lower()))
    return out


class _StyleCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.inline: list[str] = []
        self.blocks: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._in_style = tag == "style"
        for name, value in attrs:
            if name == "style" and value:
                self.inline.append(value)

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self.blocks.append(data)


def _all_background_values() -> list[tuple[str, str, str]]:
    found = []
    for path in sorted(WEB_DIR.rglob("*")):
        rel = str(path.relative_to(REPO))
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        css_sources: list[str] = []
        if path.suffix == ".css":
            css_sources.append(text)
        elif path.suffix == ".html":
            collector = _StyleCollector()
            collector.feed(text)
            css_sources += collector.blocks + ["x{" + s + "}" for s in collector.inline]
        elif path.suffix == ".js":
            for m in re.finditer(r"\.(background(?:Color)?)\s*=\s*([^;\n]+)", text):
                found.append((rel, m.group(1), m.group(2).strip().strip("'\"`").lower()))
            for m in re.finditer(r"setProperty\(\s*[\"'](background(?:-color)?)[\"']\s*,\s*([^)]+)\)", text):
                found.append((rel, m.group(1), m.group(2).strip().strip("'\"`").lower()))
            for m in re.finditer(r"cssText\s*=\s*([^;\n]+)", text):
                css_sources.append("x{" + m.group(1).strip("'\"`") + "}")
        for css in css_sources:
            for prop, value in _declarations(css):
                if prop.startswith("background"):
                    found.append((rel, prop, value))
    return found


def test_every_background_is_pure_white_or_transparent() -> None:
    values = _all_background_values()
    assert values, "no background declarations found: the stylesheet must declare white surfaces explicitly"
    bad = [f"{rel}: {prop}: {value}" for rel, prop, value in values
           if prop not in BACKGROUND_PROPS or value.replace("!important", "").strip() not in ALLOWED_BACKGROUNDS]
    assert not bad, (
        "Every workbench surface must be pure white. Use `background: #ffffff` (or transparent) and build hierarchy "
        "with 1px #d4d4d8 borders and ink colour, never a grey, tinted, dark or gradient fill:\n" + "\n".join(bad)
    )


def test_white_check_catches_violations() -> None:
    assert ("background", "#fafafa") in _declarations(".x { background: #FAFAFA; }")
    assert _declarations("a{background-color:rgba(0,0,0,.04)}") == [("background-color", "rgba(0,0,0,.04)")]


def test_light_scheme_and_default_surfaces_are_pinned() -> None:
    css = (WEB_DIR / "app.css").read_text(encoding="utf-8")
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert "color-scheme: light" in css and '<meta name="color-scheme" content="light">' in html
    assert "dialog::backdrop" in css
    for tag in ("button", "input", "table", "pre", "code", "dialog"):
        assert re.search(rf"(^|,)\s*{tag}\s*[,{{]", css, re.M), f"{tag} must get an explicit white background"


def test_workbench_loads_no_external_resources() -> None:
    for path in WEB_DIR.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert "https://" not in text and "http://" not in text, f"{path.name} references an external URL"


async def test_index_and_static_assets() -> None:
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        index = await c.get("/")
        assert index.status_code == 200 and "spec2driver Workbench" in index.text
        for asset in ("/static/app.css", "/static/app.js"):
            assert (await c.get(asset)).status_code == 200


async def test_chips_endpoint_lists_every_generated_crate() -> None:
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        chips = (await c.get("/api/chips")).json()["chips"]
    crates = {d.name for d in (REPO / "generated_crates").iterdir() if (d / "ir.json").is_file()}
    assert {c["chip_id"] for c in chips} == crates and len(chips) == 36
    bme = next(c for c in chips if c["chip_id"] == "bme280")
    assert bme["tier"] == 1 and bme["demo"] is True and bme["gate1a"] and bme["gate1b"] and bme["gate2"]
    assert {c["tier"] for c in chips} == {1, 2}


async def test_files_endpoint_serves_the_four_crate_files() -> None:
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        data = (await c.get("/api/chips/bme280/files")).json()
        unknown = await c.get("/api/chips/nope/files")
        traversal = await c.get("/api/chips/..%2F..%2Fetc/files")
    crate = REPO / "generated_crates" / "bme280"
    assert set(data["files"]) == {"src/regs.rs", "src/lib.rs", "tests/bus_sim.rs", "ir.json"}
    assert data["files"]["src/regs.rs"] == (crate / "src" / "regs.rs").read_text(encoding="utf-8")
    ir = json.loads(data["files"]["ir.json"])
    assert len(data["registers"]) == len(ir["registers"])
    assert data["source_pages"] == sorted({r["source_page"] for r in ir["registers"]})
    assert unknown.status_code == 404 and traversal.status_code == 404


async def test_page_endpoint_renders_and_bounds_pages() -> None:
    pdf = REPO / "datasheets" / "pdfs" / "bme280.pdf"
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        page = await c.get("/api/chips/bme280/page/1")
        zero = await c.get("/api/chips/bme280/page/0")
        beyond = await c.get("/api/chips/bme280/page/9999")
    if pdf.is_file():
        assert page.status_code == 200 and page.headers["content-type"] == "image/png"
        assert page.content.startswith(b"\x89PNG")
    else:
        assert page.status_code == 404 and "fetch_datasheets.py" in page.json()["error"]
    assert zero.status_code == 404 and beyond.status_code == 404


async def test_budget_endpoint_matches_the_trace() -> None:
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        budget = (await c.get("/api/budget")).json()
    records = read_trace(REPO / "traces" / "trace.jsonl")
    assert budget["total_calls"] == len(records)
    assert budget["total_cost_usd"] == pytest.approx(sum(r.cost_usd for r in records), abs=1e-6)
    assert budget["calls_over_200k"] == 0 and budget["hard_cap_usd"] == 8.50
    assert budget["remaining_usd"] == pytest.approx(8.50 - budget["total_cost_usd"], abs=1e-6)


async def test_benchmark_endpoint_serves_report_and_recent_trace() -> None:
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        data = (await c.get("/api/benchmark")).json()
    assert len(data["report"]["gate3_ground_truth"]["per_chip"]) == len(list((REPO / "ground_truth").glob("*.json")))
    assert data["report"]["ablation"]["chips"]
    assert 0 < len(data["recent_trace"]) <= 25


async def test_origin_guard_refuses_foreign_hosts_and_cross_site_posts() -> None:
    app = create_app(REPO, _settings("test-key"), port=PORT)
    async with _client(app) as c:
        rebinding = await c.get("/api/budget", headers={"Host": "evil.example:8421"})
        cross = await c.post("/api/compile", json={"confirm": True}, headers={"Origin": "http://evil.example"})
        no_origin = await c.post("/api/jobs/cargo", json={"scope": "all"})
    assert rebinding.status_code == 403 and cross.status_code == 403 and no_origin.status_code == 403
    assert app.state.workbench.jobs == {}


@dataclass
class FakeEvent:
    chip_id: str
    stage: str
    effort: str | None = None
    pages_kept: int | None = None
    pages_total: int | None = None
    gate1a: bool | None = None
    gate1b: bool | None = None
    gate2: bool | None = None
    retries: int = 0
    cost_usd: float = 0.0
    error: str | None = None


@dataclass
class FakeOutcome:
    chip_id: str
    passed: bool = True
    healed_on_attempt: int | None = None


@dataclass
class FakeResult:
    outcomes: list[FakeOutcome]
    summary: dict[str, Any]


@dataclass
class FakeRunner:
    calls: list[dict[str, Any]] = field(default_factory=list)
    gate: asyncio.Event | None = None

    async def __call__(self, settings: Any, root: Path, **kwargs: Any) -> FakeResult:
        self.calls.append(kwargs)
        if self.gate is not None:
            await self.gate.wait()
        on_event = kwargs["on_event"]
        on_event(FakeEvent("bme280", "triage", "minimal", 25, 60), {"total_cost_usd": 0.9, "calls": 396})
        on_event(FakeEvent("bme280", "done", None, 25, 60, True, True, True, 1, 0.02), {"total_cost_usd": 0.92})
        return FakeResult([FakeOutcome("bme280", True, 1)], {"total_cost_usd": 0.92})


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("workbench tests must never open a network connection")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def _sse_events(text: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


async def test_paid_compile_requires_confirm_nonce_and_key(no_network: None) -> None:
    runner = FakeRunner()
    app = create_app(REPO, _settings("test-key"), port=PORT, demo_runner=runner)
    keyless = create_app(REPO, _settings(None), port=PORT, demo_runner=runner)
    async with _client(app) as c, _client(keyless) as k:
        unconfirmed = await c.post("/api/compile", json={"nonce": "x"}, headers=ORIGIN)
        truthy = await c.post("/api/compile", json={"confirm": "yes"}, headers=ORIGIN)
        no_nonce = await c.post("/api/compile", json={"confirm": True}, headers=ORIGIN)
        forged = await c.post("/api/compile", json={"confirm": True, "nonce": "forged"}, headers=ORIGIN)
        key_nonce = (await k.get("/api/compile/quote")).json()["nonce"]
        missing_key = await k.post("/api/compile", json={"confirm": True, "nonce": key_nonce}, headers=ORIGIN)
    assert unconfirmed.status_code == 428 and truthy.status_code == 428
    assert no_nonce.status_code == 403 and forged.status_code == 403 and missing_key.status_code == 412
    assert runner.calls == []


async def test_confirmed_compile_streams_stage_events_and_nonce_is_single_use(no_network: None) -> None:
    runner = FakeRunner()
    app = create_app(REPO, _settings("test-key"), port=PORT, demo_runner=runner)
    async with _client(app) as c:
        quote = (await c.get("/api/compile/quote")).json()
        assert quote["has_api_key"] is True and quote["budget"]["hard_cap_usd"] == 8.50
        assert quote["demo_chips"] == ["ads1115", "bme280", "ina219"]
        body = {"confirm": True, "nonce": quote["nonce"], "inject_fault": True}
        started = await c.post("/api/compile", json=body, headers=ORIGIN)
        assert started.status_code == 202
        events = _sse_events((await c.get(f"/api/jobs/{started.json()['job_id']}/events")).text)
        replay = await c.post("/api/compile", json=body, headers=ORIGIN)
    assert replay.status_code == 403
    assert len(runner.calls) == 1 and runner.calls[0]["inject_fault"] is True and runner.calls[0]["force"] is True
    kinds = [e["type"] for e in events]
    assert kinds[0] == "log" and kinds[-1] == "end" and "compile_summary" in kinds
    stages = [e for e in events if e["type"] == "stage"]
    assert [s["stage"] for s in stages] == ["triage", "done"] and stages[-1]["spend_usd"] == 0.92
    summary = next(e for e in events if e["type"] == "compile_summary")
    assert (summary["passed"], summary["healed"], summary["failed"]) == (1, 1, 0)


async def test_only_one_job_runs_at_a_time(no_network: None) -> None:
    runner = FakeRunner(gate=asyncio.Event())
    app = create_app(REPO, _settings("test-key"), port=PORT, demo_runner=runner)
    async with _client(app) as c:
        first = (await c.get("/api/compile/quote")).json()["nonce"]
        second = (await c.get("/api/compile/quote")).json()["nonce"]
        ok = await c.post("/api/compile", json={"confirm": True, "nonce": first}, headers=ORIGIN)
        busy = await c.post("/api/compile", json={"confirm": True, "nonce": second}, headers=ORIGIN)
        cargo_busy = await c.post("/api/jobs/cargo", json={"scope": "all"}, headers=ORIGIN)
        assert runner.gate is not None
        runner.gate.set()
        await c.get(f"/api/jobs/{ok.json()['job_id']}/events")
    assert ok.status_code == 202 and busy.status_code == 409 and cargo_busy.status_code == 409
    assert len(runner.calls) == 1


async def test_cargo_job_rejects_unknown_scope_and_chip() -> None:
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        bad_scope = await c.post("/api/jobs/cargo", json={"scope": "rm -rf"}, headers=ORIGIN)
        bad_chip = await c.post("/api/jobs/cargo", json={"scope": "chip", "chip_id": "--workspace"}, headers=ORIGIN)
    assert bad_scope.status_code == 400 and bad_chip.status_code == 404


@pytest.mark.cargo
@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
async def test_cargo_stream_runs_real_tests_for_one_crate() -> None:
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        job = await c.post("/api/jobs/cargo", json={"scope": "chip", "chip_id": "tmp102"}, headers=ORIGIN)
        assert job.status_code == 202
        events = _sse_events((await c.get(f"/api/jobs/{job.json()['job_id']}/events", timeout=600)).text)
    summary = next(e for e in events if e["type"] == "cargo_summary")
    assert summary["exit_code"] == 0 and summary["failed"] == 0 and summary["passed"] > 0
    lines = [e["line"] for e in events if e["type"] == "log"]
    assert lines[0].startswith("$ cargo test") and "-p" in lines[0]
    assert any(line.startswith("test result: ok") for line in lines)


async def test_real_demo_runner_wiring_without_a_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spec2driver.runner import run_demo

    pdfs = REPO / "datasheets" / "pdfs"
    if not (pdfs / "bme280.pdf").is_file():
        pytest.skip("datasheet PDFs not fetched")
    (tmp_path / "datasheets").mkdir()
    (tmp_path / "datasheets" / "pdfs").symlink_to(pdfs)
    shutil.copy(REPO / "datasheets" / "manifest.json", tmp_path / "datasheets" / "manifest.json")
    attempts: list[Any] = []

    def record(*args: Any, **kwargs: Any) -> Any:
        attempts.append(args)
        raise OSError("network disabled in tests")

    monkeypatch.setattr(socket, "create_connection", record)
    monkeypatch.setattr(socket.socket, "connect", record)
    settings = Settings(repo_root=tmp_path, model_api_key=None, hard_cap_usd=8.50, ingest_mode="png",
                        cargo_target_dir=tmp_path / "work" / "cargo_target")
    events: list[tuple[Any, dict[str, Any]]] = []
    result = await run_demo(settings, tmp_path, inject_fault=True, on_event=lambda e, s: events.append((e, s)))
    assert attempts == []
    assert sorted(o.chip_id for o in result.outcomes) == ["ads1115", "bme280", "ina219"]
    assert not any(o.passed for o in result.outcomes)
    assert all("MODEL_API_KEY" in (o.error or "") for o in result.outcomes)
    assert events and {e.chip_id for e, _ in events} == {"ads1115", "bme280", "ina219"}
    trace = tmp_path / "traces" / "trace.jsonl"
    assert not trace.exists() or trace.read_text(encoding="utf-8") == ""
    windows = json.loads((tmp_path / "traces" / "demo_runs.json").read_text(encoding="utf-8"))["windows"]
    assert len(windows) == 1 and windows[0]["note"] == "spec2driver run --demo --inject-demo-fault"


def _sample_pdf_bytes(text: str) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), text)
        return bytes(doc.tobytes())


async def test_files_extra_fields_and_zip_download() -> None:
    async with _client(create_app(REPO, _settings(), port=PORT)) as c:
        files_resp = await c.get("/api/chips/bme280/files")
        zip_resp = await c.get("/api/chips/bme280/download")
        missing_zip = await c.get("/api/chips/does_not_exist/download")
    assert files_resp.status_code == 200
    data = files_resp.json()
    assert set(data["extra_files"]) == {"Cargo.toml", "quickstart.rs", "README.md"}
    assert "Driver::new" in data["extra_files"]["quickstart.rs"]
    assert data["bus"]["protocol"] == "i2c"
    assert any(r["bitfields"] for r in data["registers"])
    assert zip_resp.status_code == 200 and zip_resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
        names = set(zf.namelist())
    assert {
        "spec2driver-bme280/Cargo.toml",
        "spec2driver-bme280/README.md",
        "spec2driver-bme280/src/lib.rs",
        "spec2driver-bme280/src/regs.rs",
        "spec2driver-bme280/tests/bus_sim.rs",
        "spec2driver-bme280/ir.json",
    } <= names
    assert missing_zip.status_code == 404


async def test_datasheet_upload_detects_metadata_and_renders_preview(tmp_path: Path, no_network: None) -> None:
    pdf_bytes = _sample_pdf_bytes("Texas Instruments TMP1075 I2C Digital Temperature Sensor SDA SCL Register Map")
    ws = tmp_path / "workspace"
    app = create_app(REPO, _settings("test-key"), port=PORT, workspace_dir=ws)
    async with _client(app) as c:
        bad = await c.post("/api/datasheets/upload?filename=notpdf.pdf", content=b"<html>nope</html>", headers=ORIGIN)
        ok = await c.post(
            "/api/datasheets/upload?filename=TMP1075_datasheet.pdf",
            content=pdf_bytes,
            headers={**ORIGIN, "Content-Type": "application/pdf"},
        )
        assert bad.status_code == 400 and ok.status_code == 200
        staged = ok.json()
        assert staged["page_count"] == 1
        assert staged["suggested"]["chip_id"] == "tmp1075"
        assert staged["suggested"]["vendor"] == "Texas Instruments"
        assert staged["suggested"]["protocol"] == "i2c"
        assert staged["quote"]["nonce"] and staged["estimated_cost_usd"] > 0
        preview = await c.get(f"/api/datasheets/staged/{staged['stage_id']}/page/1")
        oob = await c.get(f"/api/datasheets/staged/{staged['stage_id']}/page/2")
    assert preview.status_code == 200 and preview.content.startswith(b"\x89PNG")
    assert oob.status_code == 404


async def test_datasheet_from_url_blocks_private_ips_and_stages_valid_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_network: None
) -> None:
    pdf_bytes = _sample_pdf_bytes("Microchip MCP9808 I2C Temperature Sensor SDA SCL")

    async def fake_fetch(url: str) -> bytes:
        assert url == "https://vendor.example/mcp9808.pdf"
        return pdf_bytes

    def fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        ip = "93.184.216.34" if host == "vendor.example" else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, int(port or 443)))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    app = create_app(REPO, _settings("test-key"), port=PORT, url_fetcher=fake_fetch, workspace_dir=tmp_path / "ws")
    async with _client(app) as c:
        blocked_local = await c.post("/api/datasheets/from-url", json={"url": "http://127.0.0.1:8421/"}, headers=ORIGIN)
        blocked_priv = await c.post("/api/datasheets/from-url", json={"url": "https://internal.local/a.pdf"}, headers=ORIGIN)
        ok = await c.post("/api/datasheets/from-url", json={"url": "https://vendor.example/mcp9808.pdf"}, headers=ORIGIN)
    assert blocked_local.status_code == 400 and blocked_priv.status_code == 400
    assert ok.status_code == 200
    assert ok.json()["suggested"]["chip_id"] == "mcp9808"
    assert ok.json()["suggested"]["vendor"] == "Microchip"


async def test_customer_single_chip_compile_uses_custom_runner_and_overlays_workspace(
    tmp_path: Path, no_network: None
) -> None:
    ws = tmp_path / "ws"
    seen: list[dict[str, Any]] = []

    async def fake_custom_runner(settings: Any, root: Path, **kwargs: Any) -> FakeResult:
        seen.append(kwargs)
        job = kwargs["job"]
        on_event = kwargs["on_event"]
        out_crate = ws / "generated_crates" / job.chip_id
        shutil.copytree(REPO / "generated_crates" / "tmp102", out_crate)
        ir_path = out_crate / "ir.json"
        ir_data = json.loads(ir_path.read_text(encoding="utf-8"))
        ir_data["chip_id"] = job.chip_id
        ir_data["part_number"] = job.part_number
        ir_data["vendor"] = job.vendor
        ir_path.write_text(json.dumps(ir_data, indent=2) + "\n", encoding="utf-8")
        on_event(FakeEvent(job.chip_id, "triage", "minimal", 1, 1), {"total_cost_usd": 0.94, "calls": 418})
        on_event(FakeEvent(job.chip_id, "done", None, 1, 1, True, True, True, 0, 0.005), {"total_cost_usd": 0.945})
        return FakeResult([FakeOutcome(job.chip_id, True, None)], {"total_cost_usd": 0.945})

    pdf_bytes = _sample_pdf_bytes("Analog Devices AD7416 I2C Temperature Sensor")
    app = create_app(REPO, _settings("test-key"), port=PORT, custom_runner=fake_custom_runner, workspace_dir=ws)
    async with _client(app) as c:
        staged = (await c.post(
            "/api/datasheets/upload?filename=ad7416.pdf",
            content=pdf_bytes,
            headers={**ORIGIN, "Content-Type": "application/pdf"},
        )).json()
        started = await c.post(
            "/api/compile",
            json={
                "confirm": True,
                "nonce": staged["quote"]["nonce"],
                "stage_id": staged["stage_id"],
                "chip_id": "ad7416",
                "part_number": "AD7416",
                "vendor": "Analog Devices",
                "protocol": "i2c",
            },
            headers=ORIGIN,
        )
        assert started.status_code == 202
        events = _sse_events((await c.get(f"/api/jobs/{started.json()['job_id']}/events")).text)
        chips = (await c.get("/api/chips")).json()["chips"]
        page = await c.get("/api/chips/ad7416/page/1")
    summary = next(e for e in events if e["type"] == "compile_summary")
    assert summary["chip_id"] == "ad7416" and summary["passed"] == 1
    assert len(seen) == 1 and seen[0]["job"].chip_id == "ad7416"
    custom = next(ch for ch in chips if ch["chip_id"] == "ad7416")
    assert custom["workspace"] is True and custom["pdf_available"] is True
    assert page.status_code == 200 and page.content.startswith(b"\x89PNG")


async def test_rebuild_validates_ir_and_isolates_workspace(tmp_path: Path, no_network: None) -> None:
    ws = tmp_path / "ws"
    settings = Settings(repo_root=REPO, model_api_key=None, hard_cap_usd=8.50, ingest_mode="png",
                        cargo_target_dir=REPO / "work" / "cargo_target_tests")
    app = create_app(REPO, settings, port=PORT, workspace_dir=ws)
    ir = json.loads((REPO / "generated_crates" / "tmp102" / "ir.json").read_text(encoding="utf-8"))
    bad_ir = json.loads(json.dumps(ir))
    bad_ir["chip_id"] = "wrong_chip"
    dup_ir = json.loads(json.dumps(ir))
    dup_ir["registers"].append(dict(dup_ir["registers"][0], name="DUP_REG"))
    async with _client(app) as c:
        mismatch = await c.post("/api/chips/tmp102/rebuild", json={"ir": bad_ir}, headers=ORIGIN)
        assert mismatch.status_code == 422
        started = await c.post("/api/chips/tmp102/rebuild", json={"ir": dup_ir}, headers=ORIGIN)
        assert started.status_code == 202
        events = _sse_events((await c.get(f"/api/jobs/{started.json()['job_id']}/events")).text)
    summary = next(e for e in events if e["type"] == "rebuild_summary")
    assert summary["chip_id"] == "tmp102" and summary["gate1a"] is False and summary["all_passed"] is False
    assert (ws / "generated_crates_failed" / "tmp102" / "ir.json").is_file()
