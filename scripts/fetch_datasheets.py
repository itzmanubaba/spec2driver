#!/usr/bin/env python3
"""Fetch the public datasheet corpus and write `datasheets/manifest.json` (Wave 5).

For every chip in `datasheets/manifest.template.json` this tries a list of candidate public URLs (manufacturer
first, well-known distributor mirrors second), keeps the first response that is a real PDF (``%PDF`` magic, opens
in PyMuPDF, >= MIN_PAGES pages), stores it at `datasheets/pdfs/<chip_id>.pdf`, and records URL, SHA-256, size and
page count. Already-downloaded valid PDFs are re-hashed, not re-fetched (pass --force to re-download).

Chips whose every candidate fails are written with ``status: "failed"`` and the per-URL errors, so the pipeline
skips them honestly instead of inventing data.

Usage: python scripts/fetch_datasheets.py [--chips bme280,ina219] [--force] [--timeout 60]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "datasheets" / "manifest.template.json"
MANIFEST = ROOT / "datasheets" / "manifest.json"
PDF_DIR = ROOT / "datasheets" / "pdfs"
MIN_PAGES = 5
MAX_BYTES = 60 * 1024 * 1024
USER_AGENT = "spec2driver-datasheet-fetch/0.1"

_TI = "https://www.ti.com/lit/ds/symlink/{}.pdf"
_ST = "https://www.st.com/resource/en/datasheet/{}.pdf"
_ADI = "https://www.analog.com/media/en/technical-documentation/data-sheets/{}.pdf"
_NXP = "https://www.nxp.com/docs/en/data-sheet/{}.pdf"
_BOSCH = "https://www.bosch-sensortec.com/media/boschsensortec/downloads/datasheets/{}.pdf"

CANDIDATE_URLS: dict[str, list[str]] = {
    "bme280": [_BOSCH.format("bst-bme280-ds002"), "https://cdn-shop.adafruit.com/datasheets/BST-BME280_DS001-10.pdf"],
    "bmp280": [_BOSCH.format("bst-bmp280-ds001"), "https://cdn-shop.adafruit.com/datasheets/BST-BMP280-DS001-11.pdf"],
    "ina219": [_TI.format("ina219")],
    "ads1115": [_TI.format("ads1115")],
    "mpu6050": [
        "https://invensense.tdk.com/wp-content/uploads/2015/02/MPU-6000-Register-Map1.pdf",
        "https://cdn.sparkfun.com/datasheets/Sensors/Accelerometers/RM-MPU-6000A.pdf",
    ],
    "mcp23017": [
        "https://ww1.microchip.com/downloads/aemDocuments/documents/APID/ProductDocuments/DataSheets/"
        "MCP23017-Data-Sheet-DS20001952.pdf",
        "https://ww1.microchip.com/downloads/en/devicedoc/20001952c.pdf",
    ],
    "lsm6ds3": [_ST.format("lsm6ds3"), _ST.format("lsm6ds3tr-c"),
                "https://cdn.sparkfun.com/assets/learn_tutorials/4/1/6/DM00133076.pdf"],
    "adxl345": [_ADI.format("ADXL345")],
    "lis3dh": [_ST.format("lis3dh"), "https://cdn-shop.adafruit.com/datasheets/LIS3DH.pdf"],
    "ds3231": [_ADI.format("DS3231"), "https://cdn-shop.adafruit.com/product-files/3013/DS3231.pdf"],
    "ina226": [_TI.format("ina226")],
    "ina260": [_TI.format("ina260")],
    "tmp102": [_TI.format("tmp102")],
    "tmp117": [_TI.format("tmp117")],
    "pct2075": [_NXP.format("PCT2075")],
    "pca9685": [_NXP.format("PCA9685")],
    "pcf8523": [_NXP.format("PCF8523")],
    "tca9548a": [_TI.format("tca9548a")],
    "tca9534": [_TI.format("tca9534")],
    "max30102": [_ADI.format("MAX30102")],
    "max17048": [_ADI.format("MAX17048-MAX17049")],
    "ads1015": [_TI.format("ads1015")],
    "bno055": [_BOSCH.format("bst-bno055-ds000"), "https://cdn-shop.adafruit.com/datasheets/BST_BNO055_DS000_12.pdf"],
    "bmi160": [_BOSCH.format("bst-bmi160-ds000")],
    "bmm150": [_BOSCH.format("bst-bmm150-ds001")],
    "bmp388": [_BOSCH.format("bst-bmp388-ds001")],
    "qmc5883l": [
        "https://cdn-learn.adafruit.com/assets/assets/000/113/957/original/QMC5883L-Datasheet-1.0.pdf",
    ],
    "hmc5883l": ["https://cdn-shop.adafruit.com/datasheets/HMC5883L_3-Axis_Digital_Compass_IC.pdf"],
    "tsl2591": ["https://cdn-shop.adafruit.com/datasheets/TSL25911_Datasheet_EN_v1.pdf"],
    "veml7700": ["https://www.vishay.com/docs/84286/veml7700.pdf"],
    "apds9960": [
        "https://docs.broadcom.com/doc/AV02-4191EN",
        "https://cdn.sparkfun.com/assets/learn_tutorials/3/2/1/Avago-APDS-9960-datasheet.pdf",
    ],
    "opt3001": [_TI.format("opt3001")],
    "bq25895": [_TI.format("bq25895")],
    "bq24195": [_TI.format("bq24195")],
    "lps22hb": [_ST.format("lps22hb")],
    "hts221": [_ST.format("hts221")],
}


def validate_pdf(data: bytes) -> int:
    """Return the page count of `data`, or raise ValueError if it is not a usable PDF."""
    if not data.startswith(b"%PDF"):
        raise ValueError("not a PDF (missing %PDF magic)")
    import pymupdf as fitz

    try:
        with fitz.open(stream=data, filetype="pdf") as doc:
            pages = int(doc.page_count)
    except Exception as exc:
        raise ValueError(f"PyMuPDF cannot open it: {exc}") from exc
    if pages < MIN_PAGES:
        raise ValueError(f"only {pages} page(s); expected a full datasheet (>= {MIN_PAGES})")
    return pages


def _download(client: httpx.Client, url: str) -> bytes:
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        buf = bytearray()
        for chunk in resp.iter_bytes():
            buf += chunk
            if len(buf) > MAX_BYTES:
                raise ValueError(f"larger than {MAX_BYTES // (1024 * 1024)} MB")
        return bytes(buf)


def fetch_one(client: httpx.Client, entry: dict[str, Any], *, force: bool) -> dict[str, Any]:
    chip = entry["chip_id"]
    dest = PDF_DIR / f"{chip}.pdf"
    out = {k: v for k, v in entry.items() if k not in ("status", "errors")}
    out["pdf_path"] = f"datasheets/pdfs/{chip}.pdf"
    urls = list(entry.get("candidate_urls") or []) + CANDIDATE_URLS.get(chip, [])
    if entry.get("url"):
        urls.insert(0, entry["url"])

    if dest.is_file() and not force:
        data = dest.read_bytes()
        try:
            pages = validate_pdf(data)
            out.update(status="ok", sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data), page_count=pages)
            out.setdefault("url", urls[0] if urls else None)
            return out
        except ValueError:
            dest.unlink()

    errors: list[str] = []
    for url in dict.fromkeys(urls):
        try:
            data = _download(client, url)
            pages = validate_pdf(data)
        except (httpx.HTTPError, ValueError) as exc:
            errors.append(f"{url}: {type(exc).__name__}: {str(exc)[:160]}")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".pdf.part")
        tmp.write_bytes(data)
        tmp.replace(dest)
        out.update(
            status="ok", url=url, sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data), page_count=pages,
            fetched_at_utc=datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )
        return out
    out.update(status="failed", errors=errors or ["no candidate URL known"])
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--chips", help="comma-separated chip_ids (default: all in the template)")
    ap.add_argument("--force", action="store_true", help="re-download even if a valid PDF exists")
    ap.add_argument("--timeout", type=float, default=60.0)
    args = ap.parse_args(argv)

    template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    entries = template["chips"]
    wanted = {c.strip() for c in args.chips.split(",")} if args.chips else None
    previous = {}
    if MANIFEST.is_file():
        previous = {c["chip_id"]: c for c in json.loads(MANIFEST.read_text(encoding="utf-8")).get("chips", [])}

    results: dict[str, dict[str, Any]] = dict(previous)
    with httpx.Client(follow_redirects=True, timeout=args.timeout, headers={"User-Agent": USER_AGENT}) as client:
        for entry in entries:
            chip = entry["chip_id"]
            if wanted is not None and chip not in wanted:
                continue
            res = fetch_one(client, {**previous.get(chip, {}), **entry}, force=args.force)
            results[chip] = res
            mark = "ok " if res["status"] == "ok" else "FAIL"
            detail = f"{res.get('page_count')} pages" if res["status"] == "ok" else res["errors"][-1]
            print(f"[{mark}] {chip:10s} {detail}", flush=True)

    order = [e["chip_id"] for e in entries]
    manifest = {
        "description": "Datasheet corpus fetched by scripts/fetch_datasheets.py (PDFs are git-ignored; re-fetch to "
        "reproduce, SHA-256 pins the exact bytes).",
        "chips": [results[c] for c in order if c in results],
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    ok = sum(1 for c in manifest["chips"] if c["status"] == "ok")
    print(f"{ok}/{len(manifest['chips'])} datasheets ok -> {MANIFEST.relative_to(ROOT)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
