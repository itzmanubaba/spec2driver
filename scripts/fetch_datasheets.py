"""Fetch the public datasheet corpus and write `datasheets/manifest.json`.

Reads `datasheets/manifest.template.json` (chip list) and `datasheets/sources.json` (URLs), downloads each
PDF, verifies it (``%PDF-`` magic + opens with PyMuPDF), hashes it, and writes the manifest. Downloaded
files are untrusted data: they are never executed and are parsed only by PyMuPDF to count pages.

Usage:
    python -I scripts/fetch_datasheets.py [--out-dir datasheets/pdfs] [--chips bme280,ina219] [--force]

Chips that cannot be fetched are kept in the manifest with ``status: "failed"`` (honest corpus accounting).
A PDF placed manually at ``<out-dir>/<chip_id>.pdf`` (e.g. fetched from another host) is verified, hashed and
accepted without re-downloading unless ``--force`` is given.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TEMPLATE = REPO_ROOT / "datasheets" / "manifest.template.json"
DEFAULT_SOURCES = REPO_ROOT / "datasheets" / "sources.json"
DEFAULT_OUT_DIR = REPO_ROOT / "datasheets" / "pdfs"
DEFAULT_MANIFEST = REPO_ROOT / "datasheets" / "manifest.json"
RELATIVE_PDF_DIR = "datasheets/pdfs"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
MAX_PDF_BYTES = 60 * 1024 * 1024


class PdfValidationError(ValueError):
    pass


@dataclass
class FetchResult:
    chip_id: str
    status: str
    url: str | None = None
    sha256: str | None = None
    page_count: int | None = None
    file_size_bytes: int | None = None
    skipped: bool = False
    errors: list[str] = field(default_factory=list)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_pdf(path: Path) -> int:
    """Return the page count of a downloaded PDF, raising PdfValidationError if it is not a usable PDF."""
    with path.open("rb") as fh:
        head = fh.read(1024)
    if not head.lstrip(b"\r\n\t \x00").startswith(b"%PDF-"):
        raise PdfValidationError("file does not start with %PDF- (likely an HTML bot wall or error page)")
    import pymupdf  # PyMuPDF; imported lazily so --help works without it

    try:
        with pymupdf.open(str(path), filetype="pdf") as doc:
            if doc.needs_pass:
                raise PdfValidationError("PDF is password protected")
            pages = int(doc.page_count)
    except PdfValidationError:
        raise
    except Exception as exc:  # PyMuPDF raises several exception types for corrupt files
        raise PdfValidationError(f"PyMuPDF could not open file: {exc}") from exc
    if pages < 1:
        raise PdfValidationError("PDF has zero pages")
    return pages


async def download_once(client: httpx.AsyncClient, url: str, dest: Path) -> None:
    """Stream `url` into a temp file next to `dest`, validate it, then atomically move it into place."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}.", suffix=".part", dir=dest.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_PDF_BYTES:
                        raise PdfValidationError(f"response exceeds {MAX_PDF_BYTES} bytes")
                    fh.write(chunk)
        validate_pdf(tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


async def fetch_chip(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    chip_id: str,
    source: dict[str, Any] | None,
    out_dir: Path,
    previous: dict[str, Any] | None,
    *,
    force: bool,
    retries: int,
) -> FetchResult:
    dest = out_dir / f"{chip_id}.pdf"
    result = FetchResult(chip_id=chip_id, status="failed")
    urls: list[str] = []
    if source:
        urls = [source["url"], *source.get("fallback_urls", [])]
    result.url = urls[0] if urls else None

    if dest.is_file() and not force:
        try:
            pages = validate_pdf(dest)
            digest = sha256_file(dest)
            prev_sha = (previous or {}).get("sha256")
            if prev_sha in (None, digest):
                result.status = "ok"
                result.sha256 = digest
                result.page_count = pages
                result.file_size_bytes = dest.stat().st_size
                result.skipped = True
                prev_url = (previous or {}).get("url")
                if prev_sha == digest and prev_url:
                    result.url = prev_url
                return result
            result.errors.append("existing file hash differs from manifest; re-downloading")
        except PdfValidationError as exc:
            result.errors.append(f"existing file invalid ({exc}); re-downloading")

    if not urls:
        result.errors.append("no URL in sources.json")
        return result

    async with sem:
        for url in urls:
            for attempt in range(1, retries + 1):
                try:
                    await download_once(client, url, dest)
                except (httpx.HTTPError, PdfValidationError, OSError) as exc:
                    msg = f"{url} attempt {attempt}: {type(exc).__name__}: {exc}"
                    result.errors.append(msg[:300])
                    is_http_status = isinstance(exc, httpx.HTTPStatusError)
                    if isinstance(exc, PdfValidationError) or (
                        is_http_status and exc.response.status_code in (401, 403, 404, 410)
                    ):
                        break  # deterministic failure; try the next fallback URL
                    await asyncio.sleep(1.5 * attempt)
                    continue
                result.status = "ok"
                result.url = url
                result.sha256 = sha256_file(dest)
                result.page_count = validate_pdf(dest)
                result.file_size_bytes = dest.stat().st_size
                return result
    return result


def load_previous_manifest(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return {c["chip_id"]: c for c in data.get("chips", []) if isinstance(c, dict) and "chip_id" in c}


def build_entry(chip: dict[str, Any], res: FetchResult | None, prev: dict[str, Any] | None) -> dict[str, Any]:
    entry = dict(chip)
    if res is None:  # chip not selected by --chips: carry forward previous result if any
        prev = prev or {}
        for key in ("url", "sha256", "page_count", "file_size_bytes", "pdf_path", "status"):
            entry[key] = prev.get(key)
        entry["pdf_path"] = entry["pdf_path"] or f"{RELATIVE_PDF_DIR}/{chip['chip_id']}.pdf"
        entry["status"] = entry["status"] or "failed"
        return entry
    entry.update(
        url=res.url,
        sha256=res.sha256,
        page_count=res.page_count,
        file_size_bytes=res.file_size_bytes,
        pdf_path=f"{RELATIVE_PDF_DIR}/{chip['chip_id']}.pdf",
        status=res.status,
    )
    if res.status != "ok":
        entry["error"] = res.errors[-1] if res.errors else "unknown error"
    return entry


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


async def run(args: argparse.Namespace) -> int:
    template = json.loads(Path(args.template).read_text(encoding="utf-8"))
    sources: dict[str, Any] = json.loads(Path(args.sources).read_text(encoding="utf-8"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(args.manifest)
    previous = load_previous_manifest(manifest_path)

    chips: list[dict[str, Any]] = template["chips"]
    selected = {c.strip() for c in args.chips.split(",") if c.strip()} if args.chips else None
    if selected:
        unknown = selected - {c["chip_id"] for c in chips}
        if unknown:
            print(f"unknown chip ids: {sorted(unknown)}", file=sys.stderr)
            return 2

    sem = asyncio.Semaphore(args.concurrency)
    timeout = httpx.Timeout(args.timeout, connect=20.0)
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
        tasks = {
            c["chip_id"]: fetch_chip(
                client,
                sem,
                c["chip_id"],
                sources.get(c["chip_id"]),
                out_dir,
                previous.get(c["chip_id"]),
                force=args.force,
                retries=args.retries,
            )
            for c in chips
            if selected is None or c["chip_id"] in selected
        }
        results = dict(zip(tasks, await asyncio.gather(*tasks.values()), strict=True))

    entries = [build_entry(c, results.get(c["chip_id"]), previous.get(c["chip_id"])) for c in chips]
    manifest = {
        "description": "Datasheet corpus manifest generated by scripts/fetch_datasheets.py from "
        "datasheets/manifest.template.json + datasheets/sources.json. PDFs are gitignored; re-fetch with the "
        "script and verify against sha256.",
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "chips": entries,
    }
    write_json_atomic(manifest_path, manifest)

    ok = [e for e in entries if e["status"] == "ok"]
    for chip_id, res in results.items():
        tag = "skip" if res.skipped else res.status
        detail = f"{res.page_count} pages" if res.status == "ok" else (res.errors[-1] if res.errors else "")
        print(f"[{tag:>6}] {chip_id:<10} {detail}")
    total_pages = sum(e["page_count"] or 0 for e in ok)
    print(f"{len(ok)}/{len(entries)} chips ok, {total_pages} total pages -> {manifest_path}")
    failed_selected = [r.chip_id for r in results.values() if r.status != "ok"]
    return 1 if failed_selected else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    p.add_argument("--sources", default=str(DEFAULT_SOURCES))
    p.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="output manifest path")
    p.add_argument("--chips", default="", help="comma-separated chip_id filter")
    p.add_argument("--force", action="store_true", help="re-download even if a valid file exists")
    p.add_argument("--concurrency", type=int, default=6)
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("--retries", type=int, default=3)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
