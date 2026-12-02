"""`spec2driver ui` workbench server: a local Starlette app over the real artifacts, cargo, and the live pipeline.

Read endpoints serve generated crates, datasheet pages, deterministic integration guides, crate zip exports, and
trace-derived spend. Customer datasheet intake stages uploaded, URL-fetched, or corpus PDFs for pre-flight
inspection and confirmed live single-chip compilation. Paid compiles require a one-time nonce plus explicit
`confirm: true`, only one job runs at a time, and every request must come from a localhost origin.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import threading
import time
import tomllib
import webbrowser
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx2
import pymupdf
import uvicorn
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from spec2driver import codegen, verifier
from spec2driver.benchmark import read_trace, spend_summary
from spec2driver.models import RegisterMapIR, VerifyReport
from spec2driver.pipeline import ChipJob, atomic_write_json
from spec2driver.runner import (
    DEFAULT_MANIFEST,
    DEMO_DIR,
    ManifestError,
    cargo_target_for,
    entry_pdf_path,
    load_manifest,
    run_custom_chip,
    run_demo,
    workspace_paths,
)

WEB_DIR = Path(__file__).resolve().parent / "web"
DEFAULT_PORT = 8421
CRATE_FILES = ("src/regs.rs", "src/lib.rs", "tests/bus_sim.rs", "ir.json")
NONCE_TTL_S = 300.0
KEEPALIVE_S = 15.0
PAGE_DPI = 120
TRACE_ROWS = 25
MAX_PDF_BYTES = 60 * 1024 * 1024
ESTIMATED_USD_PER_PAGE = 0.00045
MIN_ESTIMATED_USD = 0.004

_LOOPBACK_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\]):\d{1,5}$")
_CHIP_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PART_TOKEN_RE = re.compile(r"\b([A-Z]{2,6}[0-9]{2,6}[A-Z0-9-]{0,5})\b")
_GENERIC_TOKENS = frozenset({
    "PDF", "REV", "PAGE", "TABLE", "FIGURE", "ROHS", "CMOS", "SMBUS", "GPIO", "UART", "FIFO", "EEPROM",
    "FLASH", "SRAM", "ARM", "RISC", "IEEE", "ISO", "AEC", "QFN", "WLCSP", "SOIC", "TSSOP", "MSOP", "DFN",
    "SOT", "BGA", "LGA", "DIP", "ESD", "HBM", "CDM", "VDD", "GND", "SDA", "SCL", "MOSI", "MISO", "SCLK",
})
_VENDOR_PATTERNS: tuple[tuple[str, str], ...] = (
    ("texas instruments", "Texas Instruments"),
    ("bosch sensortec", "Bosch Sensortec"),
    ("stmicroelectronics", "STMicroelectronics"),
    ("analog devices", "Analog Devices"),
    ("maxim integrated", "Analog Devices / Maxim"),
    ("nxp semiconductors", "NXP"),
    ("microchip technology", "Microchip"),
    ("microchip", "Microchip"),
    ("vishay", "Vishay"),
    ("sensirion", "Sensirion"),
    ("infineon", "Infineon"),
    ("ams osram", "ams OSRAM"),
    ("ams ag", "ams OSRAM"),
    ("invensense", "TDK InvenSense"),
    ("tdk", "TDK InvenSense"),
    ("honeywell", "Honeywell"),
    ("broadcom", "Broadcom"),
    ("avago", "Broadcom"),
    ("renesas", "Renesas"),
    ("nordic semiconductor", "Nordic Semiconductor"),
    ("rohm semiconductor", "ROHM"),
    ("melexis", "Melexis"),
    ("onsemi", "onsemi"),
    ("on semiconductor", "onsemi"),
    ("qst", "QST"),
    ("bosch", "Bosch Sensortec"),
    ("nxp", "NXP"),
)
_FETCH_HEADERS = {
    "User-Agent": "spec2driver-workbench/0.1",
    "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
}

DemoRunner = Callable[..., Awaitable[Any]]
CustomRunner = Callable[..., Awaitable[Any]]
UrlFetcher = Callable[[str], Awaitable[bytes]]


@dataclass
class StagedPdf:
    stage_id: str
    path: Path
    filename: str
    page_count: int
    file_size_bytes: int
    sha256: str
    suggested: dict[str, str]
    estimated_cost_usd: float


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
    custom_runner: CustomRunner = run_custom_chip
    url_fetcher: UrlFetcher | None = None
    workspace_dir: Path | None = None
    jobs: dict[str, Job] = field(default_factory=dict)
    nonces: dict[str, float] = field(default_factory=dict)
    staged: dict[str, StagedPdf] = field(default_factory=dict)
    active: Job | None = None

    @property
    def busy(self) -> bool:
        return self.active is not None and not self.active.done

    @property
    def active_workspace_dir(self) -> Path:
        return self.workspace_dir if self.workspace_dir is not None else self.root / DEMO_DIR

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


def sanitize_chip_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", raw.strip().lower()).strip("_")
    if not cleaned:
        cleaned = "custom_chip"
    elif cleaned[0].isdigit():
        cleaned = "chip_" + cleaned
    return cleaned[:32].rstrip("_") or "custom_chip"


def _custom_manifest_path(ws_dir: Path) -> Path:
    return ws_dir / "custom_manifest.json"


def _load_custom_manifest(ws_dir: Path | None) -> dict[str, dict[str, Any]]:
    if ws_dir is None:
        return {}
    path = _custom_manifest_path(ws_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    chips = data.get("chips") if isinstance(data, dict) else None
    if not isinstance(chips, dict):
        return {}
    return {str(k): v for k, v in chips.items() if isinstance(v, dict)}


def _save_custom_manifest_entry(ws_dir: Path, chip_id: str, entry: dict[str, Any]) -> None:
    chips = _load_custom_manifest(ws_dir)
    chips[chip_id] = entry
    atomic_write_json(_custom_manifest_path(ws_dir), {"chips": chips})


def _manifest(root: Path) -> dict[str, dict[str, Any]]:
    try:
        entries = load_manifest(root / DEFAULT_MANIFEST)
    except ManifestError:
        return {}
    return {str(e["chip_id"]): e for e in entries}


def _crates_dir(state: WorkbenchState) -> Path:
    return Path(state.settings.generated_crates_dir)


def _known_chips(state: WorkbenchState) -> dict[str, tuple[Path, bool]]:
    found: dict[str, tuple[Path, bool]] = {}
    crates = _crates_dir(state)
    if crates.is_dir():
        for d in sorted(crates.iterdir()):
            if (d / "Cargo.toml").is_file() and (d / "ir.json").is_file():
                found[d.name] = (d, False)
    if state.workspace_dir is not None:
        paths = workspace_paths(state.root, state.workspace_dir)
        for directory in (paths.failed_dir, paths.crates_dir):
            if not directory.is_dir():
                continue
            for d in sorted(directory.iterdir()):
                if (d / "Cargo.toml").is_file() and (d / "ir.json").is_file():
                    found[d.name] = (d, True)
    return found


def _verify_report(state: WorkbenchState, chip_id: str, *, is_workspace: bool) -> VerifyReport | None:
    if is_workspace and state.workspace_dir is not None:
        path = workspace_paths(state.root, state.workspace_dir).work_dir / chip_id / "verify_report.json"
    else:
        path = Path(state.settings.work_dir) / chip_id / "verify_report.json"
    try:
        return VerifyReport.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _chip_pdf_info(state: WorkbenchState, chip_id: str) -> tuple[Path | None, int | None]:
    custom = _load_custom_manifest(state.workspace_dir).get(chip_id)
    if custom:
        raw_path = custom.get("pdf_path")
        pdf = Path(str(raw_path)) if raw_path else None
        if pdf is not None and not pdf.is_absolute():
            pdf = state.root / pdf
        if pdf is not None and pdf.is_file():
            pages = custom.get("page_count")
            return pdf, int(pages) if pages is not None else None
    entry = _manifest(state.root).get(chip_id)
    if entry:
        pdf = entry_pdf_path(state.root, entry)
        pages = entry.get("page_count")
        return pdf, int(pages) if pages is not None else None
    return None, None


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


def _chip_or_none(request: Request) -> tuple[str, Path, bool] | None:
    chip_id = str(request.path_params["chip_id"])
    found = _known_chips(_state(request)).get(chip_id)
    if found is None:
        return None
    return chip_id, found[0], found[1]


def _infer_metadata(text: str, filename: str) -> dict[str, str]:
    lower = text.lower()
    vendor = "Custom Semiconductor"
    for needle, label in _VENDOR_PATTERNS:
        if needle in lower:
            vendor = label
            break

    stem = Path(filename).stem
    stem_clean = re.sub(r"(?i)[_\-\s]*(datasheet|data[_\-]?sheet|rev[a-z0-9.\-]*|ds\d*)$", "", stem).strip("_- ")
    part_number = ""
    if stem_clean and re.search(r"[a-zA-Z]", stem_clean) and re.search(r"[0-9]", stem_clean):
        part_number = re.sub(r"[^A-Za-z0-9\-]+", "", stem_clean).upper()
    if not part_number:
        for match in _PART_TOKEN_RE.finditer(text):
            token = match.group(1)
            if token not in _GENERIC_TOKENS and not token.isdigit():
                part_number = token
                break
    if not part_number:
        part_number = re.sub(r"[^A-Za-z0-9\-]+", "", stem_clean or stem).upper() or "CUSTOM"

    i2c_hits = len(re.findall(r"\b(?:i2c|i²c|smbus|sda|scl|two-wire)\b", lower))
    spi_hits = len(re.findall(r"\b(?:spi|mosi|miso|sclk|csb|ncs|4-wire)\b", lower))
    protocol = "spi" if spi_hits >= 2 and spi_hits > i2c_hits * 1.5 else "i2c"
    return {
        "chip_id": sanitize_chip_id(part_number),
        "part_number": part_number[:48],
        "vendor": vendor,
        "protocol": protocol,
    }


def _inspect_pdf_bytes(data: bytes, filename: str, overrides: dict[str, str] | None = None) -> dict[str, Any]:
    if not data:
        raise ValueError("uploaded file is empty")
    if len(data) > MAX_PDF_BYTES:
        raise ValueError(f"PDF exceeds {MAX_PDF_BYTES // (1024 * 1024)} MB limit")
    if not data.lstrip(b"\r\n\t \x00").startswith(b"%PDF-"):
        raise ValueError("file does not start with %PDF- (not a valid PDF datasheet)")
    try:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass:
                raise ValueError("PDF is password protected")
            page_count = int(doc.page_count)
            if page_count < 1:
                raise ValueError("PDF has zero pages")
            early_text = "\n".join(doc[i].get_text("text") for i in range(min(3, page_count)))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"PyMuPDF could not open PDF: {exc}") from exc

    suggested = _infer_metadata(early_text, filename)
    if overrides:
        for key in ("chip_id", "part_number", "vendor", "protocol"):
            val = overrides.get(key)
            if val:
                suggested[key] = sanitize_chip_id(val) if key == "chip_id" else str(val)
    return {
        "filename": Path(filename).name or "datasheet.pdf",
        "page_count": page_count,
        "file_size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "suggested": suggested,
        "estimated_cost_usd": round(max(MIN_ESTIMATED_USD, page_count * ESTIMATED_USD_PER_PAGE), 4),
    }


def _stage_pdf(state: WorkbenchState, data: bytes, info: dict[str, Any]) -> StagedPdf:
    stage_id = secrets.token_hex(8)
    uploads_dir = state.active_workspace_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    path = uploads_dir / f"{stage_id}.pdf"
    tmp = uploads_dir / f".{stage_id}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, path)
    staged = StagedPdf(
        stage_id=stage_id,
        path=path,
        filename=str(info["filename"]),
        page_count=int(info["page_count"]),
        file_size_bytes=int(info["file_size_bytes"]),
        sha256=str(info["sha256"]),
        suggested=dict(info["suggested"]),
        estimated_cost_usd=float(info["estimated_cost_usd"]),
    )
    state.staged[stage_id] = staged
    return staged


def _stage_response(state: WorkbenchState, staged: StagedPdf) -> JSONResponse:
    return JSONResponse({
        "stage_id": staged.stage_id,
        "filename": staged.filename,
        "page_count": staged.page_count,
        "file_size_bytes": staged.file_size_bytes,
        "sha256": staged.sha256,
        "suggested": staged.suggested,
        "estimated_cost_usd": staged.estimated_cost_usd,
        "quote": {
            "nonce": state.issue_nonce(),
            "nonce_ttl_s": NONCE_TTL_S,
            "has_api_key": bool(state.settings.has_api_key),
            "model": state.settings.model,
            "budget": _budget(state),
        },
    })


def _validate_public_url(raw_url: str) -> str:
    url = raw_url.strip()
    if url and "://" not in url and "/" in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("URL must start with http:// or https:// and include a host")
    host = parsed.hostname
    if host.lower() in {"localhost", "localhost.localdomain"}:
        raise ValueError("refusing local or private address")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"could not resolve host {host!r}: {exc}") from exc
    if not infos:
        raise ValueError(f"could not resolve host {host!r}")
    for _family, _kind, _proto, _canon, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global:
            raise ValueError("refusing non-public IP address")
    return url


async def _default_fetch_url(url: str) -> bytes:
    timeout = httpx2.Timeout(45.0, connect=15.0)
    async with (
        httpx2.AsyncClient(headers=_FETCH_HEADERS, follow_redirects=True, timeout=timeout) as client,
        client.stream("GET", url) as resp,
    ):
        resp.raise_for_status()
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > MAX_PDF_BYTES:
                raise ValueError(f"PDF exceeds {MAX_PDF_BYTES // (1024 * 1024)} MB limit")
        return bytes(buf)


def _render_quickstart_rs(ir: RegisterMapIR) -> str:
    ctx = codegen.build_context(ir)
    lib = ctx["lib_name"]
    regs = ctx["registers"]
    read_reg = next((r for r in regs if r["readable"]), None)
    write_reg = next((r for r in regs if r["writable"] and r["fields"]), None) or next(
        (r for r in regs if r["writable"]), None
    )
    lines = [
        f"use {lib}::{{Driver, DriverError, regs}};",
        "",
    ]
    if ctx["protocol"] == "i2c":
        lines.extend([
            "use embedded_hal::i2c::I2c;",
            "",
            f"pub fn bring_up_{ir.chip_id}<I2C, E>(i2c: I2C) -> Result<Driver<I2C>, DriverError<E>>",
            "where",
            "    I2C: I2c<Error = E>,",
            "{",
            "    let mut driver = Driver::new(i2c);",
        ])
    else:
        lines.extend([
            "use embedded_hal::spi::SpiDevice;",
            "",
            f"pub fn bring_up_{ir.chip_id}<SPI, E>(spi: SPI) -> Result<Driver<SPI>, DriverError<E>>",
            "where",
            "    SPI: SpiDevice<Error = E>,",
            "{",
            "    let mut driver = Driver::new(spi);",
        ])
    if ctx["chip_id_check"]:
        lines.append("    driver.verify_chip_id()?;")
    lines.append("    driver.init()?;")
    if read_reg is not None:
        lines.append(f"    let _raw = driver.read_{read_reg['snake']}()?;")
    if write_reg is not None:
        reset_expr = write_reg["reset"] if write_reg["reset"] is not None else "0x00"
        setter = next((f for f in write_reg["fields"] if f["setter"]), None)
        if write_reg["fields"] and setter is not None:
            lines.append(
                f"    let cfg = regs::{write_reg['bits_struct']}::from_raw({reset_expr})"
                f".with_{setter['method']}(1);"
            )
            lines.append(f"    driver.write_{write_reg['snake']}(cfg.raw())?;")
        else:
            lines.append(f"    driver.write_{write_reg['snake']}({reset_expr})?;")
    lines.extend(["    Ok(driver)", "}"])
    return "\n".join(lines) + "\n"


def _render_crate_readme(ir: RegisterMapIR) -> str:
    ctx = codegen.build_context(ir)
    quickstart = _render_quickstart_rs(ir)
    pkg = f"spec2driver-{ir.chip_id}"
    lines = [
        f"# {pkg}",
        "",
        f"`#![no_std]` `{ir.bus.protocol.upper()}` Rust driver for **{ir.part_number}** ({ir.vendor}), "
        "compiled from its PDF datasheet by `spec2driver`.",
        "",
        "## Quickstart",
        "",
        "Add the crate to your firmware `Cargo.toml`:",
        "",
        "```toml",
        "[dependencies]",
        f'{pkg} = {{ path = "./{pkg}" }}',
        'embedded-hal = "1.0"',
        "```",
        "",
        "Bring up the device in `#![no_std]` Rust:",
        "",
        "```rust",
        quickstart.rstrip(),
        "```",
        "",
        "## Verify locally",
        "",
        "Run the generated unit tests and `embedded-hal-mock` bus-simulation suite:",
        "",
        "```bash",
        "cargo test",
        "```",
        "",
        f"## Register map ({len(ir.registers)} registers)",
        "",
        "| Register | Address | Width | Access | Reset | Datasheet page |",
        "| :--- | :--- | ---: | :---: | :--- | ---: |",
    ]
    for r in ctx["registers"]:
        reset = r["reset"] if r["reset"] is not None else "-"
        lines.append(
            f"| `{r['name']}` | `{r['address']}` | {r['width_bits']} | `{r['access']}` | `{reset}` | p.{r['source_page']} |"
        )
    return "\n".join(lines) + "\n"


def _crate_zip_bytes(chip_id: str, crate: Path, ir: RegisterMapIR) -> bytes:
    buf = io.BytesIO()
    prefix = f"spec2driver-{chip_id}"
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in ("Cargo.toml", "src/lib.rs", "src/regs.rs", "tests/bus_sim.rs", "ir.json"):
            file_path = crate / rel
            if file_path.is_file():
                zf.writestr(f"{prefix}/{rel}", file_path.read_text(encoding="utf-8"))
        zf.writestr(f"{prefix}/README.md", _render_crate_readme(ir))
    return buf.getvalue()


async def index(request: Request) -> Response:
    return FileResponse(WEB_DIR / "index.html", media_type="text/html")


async def api_chips(request: Request) -> Response:
    state = _state(request)
    manifest = _manifest(state.root)
    custom_manifest = _load_custom_manifest(state.workspace_dir)
    rows = []
    for chip_id, (crate, is_workspace) in _known_chips(state).items():
        entry = custom_manifest.get(chip_id) or manifest.get(chip_id, {})
        report = _verify_report(state, chip_id, is_workspace=is_workspace)
        ir = RegisterMapIR.model_validate_json((crate / "ir.json").read_text(encoding="utf-8"))
        pdf_path, page_count = _chip_pdf_info(state, chip_id)
        rows.append({
            "chip_id": chip_id,
            "part_number": ir.part_number,
            "vendor": ir.vendor,
            "protocol": ir.bus.protocol,
            "tier": entry.get("tier"),
            "demo": entry.get("demo") is True,
            "workspace": is_workspace,
            "registers": len(ir.registers),
            "page_count": page_count,
            "pdf_available": pdf_path is not None and pdf_path.is_file(),
            "gate1a": report.gate1a_pass if report else None,
            "gate1b": report.gate1b_pass if report else None,
            "gate2": report.gate2_pass if report else None,
            "healed_on_attempt": report.healed_on_attempt if report else None,
        })
    rows.sort(key=lambda r: (0 if r["workspace"] else 1, str(r["chip_id"])))
    return JSONResponse({"chips": rows})


async def api_chip_files(request: Request) -> Response:
    found = _chip_or_none(request)
    if found is None:
        return _error(404, "unknown chip")
    chip_id, crate, is_workspace = found
    files = {rel: (crate / rel).read_text(encoding="utf-8") for rel in CRATE_FILES if (crate / rel).is_file()}
    ir = RegisterMapIR.model_validate_json(files["ir.json"])
    ctx = codegen.build_context(ir)
    ctx_by_name = {r["name"]: r for r in ctx["registers"]}
    registers = []
    for r in sorted(ir.registers, key=lambda reg: reg.address_int):
        c_reg = ctx_by_name.get(r.name, {})
        bitfields = [
            {
                "name": f["name"],
                "method": f["method"],
                "msb": f["msb"],
                "lsb": f["lsb"],
                "width": f["msb"] - f["lsb"] + 1,
                "mask_int": f["mask_int"],
                "access": f["access"],
                "getter": f["getter"],
                "setter": f["setter"],
                "description": f["description"],
            }
            for f in c_reg.get("fields", [])
        ]
        registers.append({
            "name": r.name,
            "address": r.address,
            "width_bits": r.width_bits,
            "access": r.access,
            "reset_value": r.reset_value,
            "source_page": r.source_page,
            "description": r.description,
            "fields": len(r.fields),
            "snake": c_reg.get("snake", r.name.lower()),
            "bits_struct": c_reg.get("bits_struct", ""),
            "bitfields": bitfields,
        })
    pages = sorted({r.source_page for r in ir.registers})
    extra_files = {
        "Cargo.toml": (crate / "Cargo.toml").read_text(encoding="utf-8") if (crate / "Cargo.toml").is_file() else "",
        "quickstart.rs": _render_quickstart_rs(ir),
        "README.md": _render_crate_readme(ir),
    }
    return JSONResponse({
        "chip_id": chip_id,
        "part_number": ir.part_number,
        "vendor": ir.vendor,
        "workspace": is_workspace,
        "bus": ir.bus.model_dump(mode="json"),
        "files": files,
        "extra_files": extra_files,
        "registers": registers,
        "source_pages": pages,
    })


async def api_chip_download(request: Request) -> Response:
    found = _chip_or_none(request)
    if found is None:
        return _error(404, "unknown chip")
    chip_id, crate, _is_workspace = found
    ir = RegisterMapIR.model_validate_json((crate / "ir.json").read_text(encoding="utf-8"))
    payload = _crate_zip_bytes(chip_id, crate, ir)
    return Response(
        payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="spec2driver-{chip_id}.zip"'},
    )


@lru_cache(maxsize=64)
def _render_page(pdf_path: str, page: int, mtime_ns: int) -> bytes:
    from spec2driver.pdf_tools import render_page_png_bytes

    return render_page_png_bytes(Path(pdf_path), page, dpi=PAGE_DPI, grayscale=False)


async def api_chip_page(request: Request) -> Response:
    found = _chip_or_none(request)
    if found is None:
        return _error(404, "unknown chip")
    chip_id, _crate, _is_workspace = found
    state = _state(request)
    pdf, total = _chip_pdf_info(state, chip_id)
    if pdf is None:
        return _error(404, "chip is not in the manifest")
    if not pdf.is_file():
        return _error(404, f"datasheet PDF not present locally; run: python scripts/fetch_datasheets.py --chips {chip_id}")
    page = int(request.path_params["page"])
    if total is None:
        from spec2driver.pdf_tools import get_pdf_info

        total = (await asyncio.to_thread(get_pdf_info, pdf)).page_count
    if not 1 <= page <= total:
        return _error(404, f"page {page} is outside 1..{total}")
    png = await asyncio.to_thread(_render_page, str(pdf), page, pdf.stat().st_mtime_ns)
    return Response(png, media_type="image/png", headers={"Cache-Control": "max-age=3600"})


async def api_datasheets_catalog(request: Request) -> Response:
    state = _state(request)
    manifest = _manifest(state.root)
    rows = []
    for chip_id, entry in sorted(manifest.items()):
        pdf = entry_pdf_path(state.root, entry)
        if not pdf.is_file():
            continue
        rows.append({
            "chip_id": chip_id,
            "part_number": str(entry.get("part_number") or chip_id.upper()),
            "vendor": str(entry.get("vendor") or "Unknown"),
            "protocol": str(entry.get("protocol") or "i2c"),
            "page_count": entry.get("page_count"),
        })
    return JSONResponse({"datasheets": rows})


async def api_datasheet_upload(request: Request) -> Response:
    state = _state(request)
    raw_name = request.query_params.get("filename") or request.headers.get("x-filename") or "datasheet.pdf"
    filename = Path(unquote(raw_name)).name or "datasheet.pdf"
    data = await request.body()
    try:
        info = await asyncio.to_thread(_inspect_pdf_bytes, data, filename)
    except ValueError as exc:
        return _error(400, str(exc))
    staged = _stage_pdf(state, data, info)
    return _stage_response(state, staged)


async def api_datasheet_from_corpus(request: Request) -> Response:
    state = _state(request)
    body = await _json_body(request)
    chip_id = str(body.get("chip_id") or "").strip()
    custom_entry = _load_custom_manifest(state.workspace_dir).get(chip_id)
    entry = custom_entry or _manifest(state.root).get(chip_id)
    if entry is None:
        return _error(404, "unknown datasheet")
    pdf, _pages = _chip_pdf_info(state, chip_id)
    if pdf is None or not pdf.is_file():
        return _error(404, f"datasheet PDF not present locally: {chip_id}")
    data = await asyncio.to_thread(pdf.read_bytes)
    overrides = {
        "chip_id": chip_id,
        "part_number": str(entry.get("part_number") or chip_id.upper()),
        "vendor": str(entry.get("vendor") or "Unknown"),
        "protocol": str(entry.get("protocol") or "i2c"),
    }
    try:
        info = await asyncio.to_thread(_inspect_pdf_bytes, data, pdf.name, overrides)
    except ValueError as exc:
        return _error(400, str(exc))
    staged = _stage_pdf(state, data, info)
    return _stage_response(state, staged)


async def api_datasheet_from_url(request: Request) -> Response:
    state = _state(request)
    body = await _json_body(request)
    raw_url = str(body.get("url") or "").strip()
    try:
        url = await asyncio.to_thread(_validate_public_url, raw_url)
    except ValueError as exc:
        return _error(400, str(exc))
    fetcher = state.url_fetcher or _default_fetch_url
    try:
        data = await fetcher(url)
    except (httpx2.HTTPError, ValueError, OSError) as exc:
        return _error(502, f"failed to fetch PDF: {exc}")
    filename = Path(unquote(urlparse(url).path)).name or "datasheet.pdf"
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    try:
        info = await asyncio.to_thread(_inspect_pdf_bytes, data, filename)
    except ValueError as exc:
        return _error(400, str(exc))
    staged = _stage_pdf(state, data, info)
    return _stage_response(state, staged)


async def api_staged_page(request: Request) -> Response:
    state = _state(request)
    stage_id = str(request.path_params["stage_id"])
    staged = state.staged.get(stage_id)
    if staged is None or not staged.path.is_file():
        return _error(404, "unknown staged datasheet")
    page = int(request.path_params["page"])
    if not 1 <= page <= staged.page_count:
        return _error(404, f"page {page} is outside 1..{staged.page_count}")
    png = await asyncio.to_thread(_render_page, str(staged.path), page, staged.path.stat().st_mtime_ns)
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


async def api_chip_rebuild(request: Request) -> Response:
    state = _state(request)
    found = _chip_or_none(request)
    if found is None:
        return _error(404, "unknown chip")
    if state.busy:
        return _error(409, "another job is running")
    chip_id, _crate, _is_workspace = found
    body = await _json_body(request)
    raw_ir = body.get("ir")
    try:
        if isinstance(raw_ir, str):
            ir = RegisterMapIR.model_validate_json(raw_ir)
        elif isinstance(raw_ir, dict):
            ir = RegisterMapIR.model_validate(raw_ir)
        else:
            return _error(400, "request body must include 'ir' JSON")
    except (ValidationError, ValueError) as exc:
        return _error(422, f"invalid RegisterMapIR: {exc}")
    if ir.chip_id != chip_id:
        return _error(422, f"ir.chip_id ({ir.chip_id!r}) must match chip_id ({chip_id!r})")

    ws = state.active_workspace_dir
    paths = workspace_paths(state.root, ws)
    target_dir = cargo_target_for(state.settings, paths.crates_dir)

    async def work(job: Job) -> None:
        job.publish({"type": "log", "line": f"rebuilding {chip_id} from edited ir.json (Stage 3 codegen + Gates 1a/1b/2, $0.00)"})
        stage_crate = paths.work_dir / chip_id / "crate"
        if stage_crate.exists():
            shutil.rmtree(stage_crate)
        report = await verifier.averify_chip(chip_id, ir, stage_crate, cargo_target_dir=target_dir)
        atomic_write_json(paths.work_dir / chip_id / "verify_report.json", report.model_dump(mode="json"))
        dest_root = paths.crates_dir if report.all_passed else paths.failed_dir
        other_root = paths.failed_dir if report.all_passed else paths.crates_dir
        dest_crate = dest_root / chip_id
        other_crate = other_root / chip_id
        if dest_crate.exists():
            shutil.rmtree(dest_crate)
        dest_crate.parent.mkdir(parents=True, exist_ok=True)
        if stage_crate.is_dir():
            shutil.move(str(stage_crate), str(dest_crate))
        else:
            codegen.generate_crate(ir, dest_crate)
        atomic_write_json(dest_crate / "ir.json", ir.model_dump(mode="json"))
        if other_crate.exists():
            shutil.rmtree(other_crate)
        if paths.crates_dir.is_dir():
            members = sorted(
                d.name for d in paths.crates_dir.iterdir() if d.is_dir() and (d / "Cargo.toml").is_file()
            )
            if members:
                codegen.write_workspace(paths.crates_dir, members)
        pdf_path, page_count = _chip_pdf_info(state, chip_id)
        if pdf_path is not None and pdf_path.is_file():
            _save_custom_manifest_entry(ws, chip_id, {
                "chip_id": chip_id,
                "part_number": ir.part_number,
                "vendor": ir.vendor,
                "protocol": ir.bus.protocol,
                "pdf_path": str(pdf_path),
                "page_count": page_count,
            })
        for failure in report.failures:
            loc = f" ({failure.register_name} p.{failure.source_page})" if failure.register_name else ""
            job.publish({"type": "log", "line": f"[{failure.gate}]{loc} {failure.error_text}"})
        status_line = (
            f"rebuild {chip_id}: gate1a={'pass' if report.gate1a_pass else 'fail'}, "
            f"gate1b={'pass' if report.gate1b_pass else 'fail'}, gate2={'pass' if report.gate2_pass else 'fail'}"
        )
        job.publish({"type": "log", "line": status_line})
        job.publish({
            "type": "rebuild_summary",
            "chip_id": chip_id,
            "gate1a": report.gate1a_pass,
            "gate1b": report.gate1b_pass,
            "gate2": report.gate2_pass,
            "all_passed": report.all_passed,
            "failures": len(report.failures),
        })

    job = state.start("rebuild", work)
    return JSONResponse({"job_id": job.job_id}, status_code=202)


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
        found = _known_chips(state).get(str(body.get("chip_id")))
        if found is None:
            return _error(404, "unknown chip")
        crate, is_workspace = found
        if is_workspace:
            target = cargo_target_for(state.settings, crate.parent)
            args = ["test", "--manifest-path", str(crate / "Cargo.toml"), "--target-dir", str(target)]
        else:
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


def _resolve_custom_job(state: WorkbenchState, body: dict[str, Any]) -> tuple[ChipJob, dict[str, Any]]:
    stage_id = body.get("stage_id")
    raw_chip_id = str(body.get("chip_id") or "").strip()
    protocol = str(body.get("protocol") or "").strip().lower()
    part_number = str(body.get("part_number") or "").strip()
    vendor = str(body.get("vendor") or "").strip()

    if isinstance(stage_id, str) and stage_id:
        staged = state.staged.get(stage_id)
        if staged is None or not staged.path.is_file():
            raise LookupError("staged datasheet not found; upload or select a PDF first")
        chip_id = sanitize_chip_id(raw_chip_id or staged.suggested["chip_id"])
        part_number = part_number or staged.suggested["part_number"]
        vendor = vendor or staged.suggested["vendor"]
        protocol = protocol or staged.suggested["protocol"]
        src_pdf = staged.path
        page_count: int | None = staged.page_count
        sha256: str | None = staged.sha256
    else:
        chip_id = sanitize_chip_id(raw_chip_id)
        pdf_path, page_count = _chip_pdf_info(state, chip_id)
        if pdf_path is None or not pdf_path.is_file():
            raise LookupError(f"no datasheet PDF available for {chip_id!r}")
        entry = _load_custom_manifest(state.workspace_dir).get(chip_id) or _manifest(state.root).get(chip_id, {})
        part_number = part_number or str(entry.get("part_number") or chip_id.upper())
        vendor = vendor or str(entry.get("vendor") or "Custom Semiconductor")
        protocol = protocol or str(entry.get("protocol") or "i2c").lower()
        src_pdf = pdf_path
        sha256 = entry.get("sha256")

    if not _CHIP_ID_RE.match(chip_id):
        raise ValueError("chip_id must match [a-z][a-z0-9_]*")
    if protocol not in {"i2c", "spi"}:
        raise ValueError("protocol must be 'i2c' or 'spi'")

    ws = state.active_workspace_dir
    pdfs_dir = ws / "pdfs"
    pdfs_dir.mkdir(parents=True, exist_ok=True)
    pdf_dest = pdfs_dir / f"{chip_id}.pdf"
    if src_pdf.resolve() != pdf_dest.resolve():
        shutil.copyfile(src_pdf, pdf_dest)

    part_clean = part_number[:64]
    vendor_clean = vendor[:64]
    meta: dict[str, Any] = {
        "chip_id": chip_id,
        "part_number": part_clean,
        "vendor": vendor_clean,
        "protocol": protocol,
        "pdf_path": str(pdf_dest),
        "page_count": page_count,
        "sha256": sha256,
    }
    job = ChipJob(
        chip_id=chip_id,
        part_number=part_clean,
        vendor=vendor_clean,
        protocol=protocol,
        pdf_path=pdf_dest,
    )
    return job, meta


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
    is_single_chip = bool(body.get("stage_id") or body.get("chip_id"))

    custom_job: ChipJob | None = None
    custom_meta: dict[str, Any] | None = None
    if is_single_chip:
        try:
            custom_job, custom_meta = _resolve_custom_job(state, body)
        except LookupError as exc:
            return _error(404, str(exc))
        except ValueError as exc:
            return _error(400, str(exc))
        _save_custom_manifest_entry(state.active_workspace_dir, custom_job.chip_id, custom_meta)

    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()

    async def work(job: Job) -> None:
        if custom_job is not None:
            banner = f"compiling {custom_job.part_number} ({custom_job.chip_id}, {custom_job.protocol.upper()})"
            if inject_fault:
                banner += " + fault self-heal"
            job.publish({"type": "log", "line": banner})
        else:
            job.publish({"type": "log", "line": "live demo compile" + (" + fault self-heal" if inject_fault else "")})

        def on_event(event: Any, summary: dict[str, Any]) -> None:
            payload = _event_payload(event, summary)
            if threading.get_ident() == loop_thread:
                job.publish(payload)
            else:
                loop.call_soon_threadsafe(job.publish, payload)

        if custom_job is not None:
            result = await state.custom_runner(
                state.settings,
                state.root,
                job=custom_job,
                inject_fault=inject_fault,
                on_event=on_event,
                workspace_dir=state.active_workspace_dir,
                force=True,
            )
        else:
            result = await state.demo_runner(
                state.settings,
                state.root,
                inject_fault=inject_fault,
                on_event=on_event,
                force=True,
            )
        outcomes = list(result.outcomes)
        summary_event: dict[str, Any] = {
            "type": "compile_summary",
            "passed": sum(1 for o in outcomes if o.passed),
            "healed": sum(1 for o in outcomes if o.passed and o.healed_on_attempt is not None),
            "failed": sum(1 for o in outcomes if not o.passed),
            "spend_usd": result.summary.get("total_cost_usd"),
        }
        if custom_job is not None:
            summary_event["chip_id"] = custom_job.chip_id
        job.publish(summary_event)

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
    """Reject requests whose Host or Origin is not a localhost address, and any POST without a matching
    Origin. This blocks DNS rebinding and cross-site POSTs to endpoints that can spend money."""

    def __init__(self, app: ASGIApp, port: int) -> None:
        self.app = app
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        self.origins = {f"http://{h}" for h in self.hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host = headers.get("host") or ""
        origin = headers.get("origin")
        refusal = None
        if host not in self.hosts and not _LOOPBACK_HOST_RE.match(host):
            refusal = "workbench only answers on its localhost address"
        else:
            allowed_origins = self.origins | {f"http://{host}"}
            if origin is not None and origin not in allowed_origins:
                refusal = "cross-origin request refused"
            elif scope["method"] == "POST" and origin is None:
                refusal = "POST requires the workbench Origin header"
        if refusal is None:
            await self.app(scope, receive, send)
            return
        await _error(403, refusal)(scope, receive, send)


def create_app(
    root: Path,
    settings: Any,
    *,
    port: int = DEFAULT_PORT,
    demo_runner: DemoRunner = run_demo,
    custom_runner: CustomRunner = run_custom_chip,
    url_fetcher: UrlFetcher | None = None,
    workspace_dir: Path | None = None,
) -> Starlette:
    routes = [
        Route("/", index),
        Route("/api/chips", api_chips),
        Route("/api/chips/{chip_id}/files", api_chip_files),
        Route("/api/chips/{chip_id}/page/{page:int}", api_chip_page),
        Route("/api/chips/{chip_id}/download", api_chip_download),
        Route("/api/chips/{chip_id}/rebuild", api_chip_rebuild, methods=["POST"]),
        Route("/api/datasheets/catalog", api_datasheets_catalog),
        Route("/api/datasheets/upload", api_datasheet_upload, methods=["POST"]),
        Route("/api/datasheets/from-corpus", api_datasheet_from_corpus, methods=["POST"]),
        Route("/api/datasheets/from-url", api_datasheet_from_url, methods=["POST"]),
        Route("/api/datasheets/staged/{stage_id}/page/{page:int}", api_staged_page),
        Route("/api/budget", api_budget),
        Route("/api/benchmark", api_benchmark),
        Route("/api/jobs/cargo", api_cargo_job, methods=["POST"]),
        Route("/api/compile/quote", api_compile_quote),
        Route("/api/compile", api_compile, methods=["POST"]),
        Route("/api/jobs/{job_id}/events", api_job_events),
        Mount("/static", StaticFiles(directory=WEB_DIR), name="static"),
    ]
    app = Starlette(routes=routes, middleware=[Middleware(LocalOriginGuard, port=port)])
    app.state.workbench = WorkbenchState(
        root=Path(root),
        settings=settings,
        port=port,
        demo_runner=demo_runner,
        custom_runner=custom_runner,
        url_fetcher=url_fetcher,
        workspace_dir=Path(workspace_dir) if workspace_dir is not None else None,
    )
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
    app = create_app(root, settings, port=port, workspace_dir=Path(root) / DEMO_DIR)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    _WorkbenchServer(config, open_url=url if open_browser else None).run()
