"""Stage 1 — page triage at ``reasoning.effort="minimal"`` (spec 02 §3).

Design decisions (documented here because the spec leaves them open):

* Pages the model does not return for its window are recorded with ``tags=["irrelevant"]`` and reason
  ``"not returned"`` and a warning is logged. If that leaves zero kept pages, the hex-pattern fallback
  (``pdf_tools.find_hex_pages``) still recovers register pages.
* Entries the model returns for pages outside its window are dropped. Duplicate entries are merged (tag union).
  Unknown tags are discarded; an entry left with no tags becomes ``irrelevant``; ``irrelevant`` combined with a
  relevant tag is stripped (the page is kept). Reasons are truncated to 200 characters.
* A response that is not even a JSON object leaves every page of that window as "not returned".
* The optional "1-page safety margin" heuristic from spec 02 §3.5 is not implemented.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from spec2driver import pdf_tools, prompts
from spec2driver.checkpoint import load_model, write_model
from spec2driver.config import MAX_OUTPUT_TOKENS
from spec2driver.ember_client import ContextBudgetError
from spec2driver.models import TriagePage, TriageResult, load_schema

log = logging.getLogger(__name__)

WINDOW_SIZE = 12
TRIAGE_DPI = 100
TRIAGE_EFFORT = "minimal"
TRIAGE_SCHEMA_NAME = "TriageWindowResult"
NOT_RETURNED_REASON = "not returned"
VALID_TAGS = ("register_map", "bitfield_detail", "bus_protocol", "init_sequence", "irrelevant")


class EmberClientLike(Protocol):
    """The subset of ``spec2driver.ember_client.EmberClient`` used by Stages 1 and 2."""

    async def create_response(
        self,
        *,
        chip_id: str,
        stage: Any,
        effort: Any,
        input: list[dict[str, Any]],
        schema_name: str | None = None,
        json_schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None,
        pages: Sequence[int] = (),
        ingest_mode: str = "png",
    ) -> Any: ...


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


def response_payload(response: Any) -> Any:
    """Return the JSON payload of an EmberResponse: ``.parsed`` if set, else ``.text`` (fences stripped)."""
    parsed = getattr(response, "parsed", None)
    if parsed is not None:
        return parsed
    text = getattr(response, "text", None) or ""
    match = _FENCE_RE.match(text)
    if match:
        text = match.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            with contextlib.suppress(json.JSONDecodeError):
                return json.loads(text[start : end + 1])
    return None


def partition_windows(page_count: int, window_size: int) -> list[list[int]]:
    if window_size < 1:
        raise ValueError("window_size must be >= 1")
    return [list(range(s, min(s + window_size, page_count + 1))) for s in range(1, page_count + 1, window_size)]


def split_half(pages: Sequence[int]) -> tuple[list[int], list[int]]:
    mid = (len(pages) + 1) // 2
    return list(pages[:mid]), list(pages[mid:])


def _clean_entry(raw: Any) -> tuple[int, list[str], str] | None:
    if not isinstance(raw, dict):
        return None
    page = raw.get("page_number")
    if isinstance(page, str) and page.strip().isdigit():
        page = int(page.strip())
    if isinstance(page, bool) or not isinstance(page, int):
        return None
    tags_raw = raw.get("tags")
    if isinstance(tags_raw, str):
        tags_raw = [tags_raw]
    tags: list[str] = []
    for tag in tags_raw if isinstance(tags_raw, list) else []:
        t = str(tag).strip().lower()
        if t in VALID_TAGS and t not in tags:
            tags.append(t)
    reason = raw.get("reason")
    return page, tags, (reason if isinstance(reason, str) else "")


def normalize_window_pages(payload: Any, window: Sequence[int]) -> list[TriagePage]:
    """Salvage a triage window response into exactly one validated TriagePage per window page."""
    window_set = set(window)
    merged: dict[int, tuple[list[str], str]] = {}
    entries = payload.get("pages") if isinstance(payload, dict) else None
    for raw in entries if isinstance(entries, list) else []:
        cleaned = _clean_entry(raw)
        if cleaned is None:
            continue
        page, tags, reason = cleaned
        if page not in window_set:
            log.debug("triage: dropping page %s outside window %s", page, list(window))
            continue
        if page in merged:
            old_tags, old_reason = merged[page]
            merged[page] = (old_tags + [t for t in tags if t not in old_tags], old_reason or reason)
        else:
            merged[page] = (tags, reason)
    result: list[TriagePage] = []
    missing: list[int] = []
    for page in window:
        if page not in merged:
            missing.append(page)
            result.append(TriagePage(page_number=page, tags=["irrelevant"], reason=NOT_RETURNED_REASON))
            continue
        tags, reason = merged[page]
        relevant = [t for t in tags if t != "irrelevant"]
        final_tags = relevant or ["irrelevant"]
        try:
            result.append(TriagePage(page_number=page, tags=final_tags, reason=reason[:200]))
        except ValidationError:  # pragma: no cover - defensive; cleaned values always validate
            missing.append(page)
            result.append(TriagePage(page_number=page, tags=["irrelevant"], reason=NOT_RETURNED_REASON))
    if missing:
        log.warning("triage: model did not classify pages %s; treating them as irrelevant", missing)
    return result


async def gather_all(*aws: Any) -> list[Any]:
    """Like ``asyncio.gather`` but lets every sibling finish (no orphaned paid calls) before re-raising."""
    results = await asyncio.gather(*aws, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            raise r
    return list(results)


def is_kept(page: TriagePage) -> bool:
    return any(t != "irrelevant" for t in page.tags)


async def triage_chip(
    client: EmberClientLike,
    *,
    chip_id: str,
    part_number: str,
    vendor: str,
    pdf_path: Path,
    work_dir: Path,
    mode: str,
    force: bool = False,
    window_size: int = WINDOW_SIZE,
    semaphore: asyncio.Semaphore | None = None,
) -> TriageResult:
    """Run (or resume) Stage 1 triage for one chip; checkpoint at ``work_dir/<chip_id>/triage.json``."""
    if mode not in pdf_tools.INGEST_MODES:
        raise ValueError(f"mode must be 'png' or 'pdf', got {mode!r}")
    checkpoint = Path(work_dir) / chip_id / "triage.json"
    if not force:
        cached = load_model(checkpoint, TriageResult)
        if cached is not None and cached.chip_id == chip_id:
            log.info("triage: %s checkpoint valid, skipping API", chip_id)
            return cached

    info = pdf_tools.get_pdf_info(pdf_path)
    if info.page_count < 1:
        raise ValueError(f"{pdf_path} has no pages")
    prefix = prompts.build_triage_prefix()
    schema = load_schema(TRIAGE_SCHEMA_NAME)
    sem = semaphore or contextlib.nullcontext()

    async def run_window(window: list[int]) -> list[TriagePage]:
        media = await asyncio.to_thread(pdf_tools.build_page_media_blocks, pdf_path, window, mode, TRIAGE_DPI)
        user = prompts.build_triage_user_message(
            chip_id=chip_id, part_number=part_number, vendor=vendor, pages=window, media_blocks=media
        )
        try:
            async with sem:  # held ONLY around the API call (never across the recursive split)
                response = await client.create_response(
                    chip_id=chip_id,
                    stage="triage",
                    effort=TRIAGE_EFFORT,
                    input=[prefix, user],
                    schema_name=TRIAGE_SCHEMA_NAME,
                    json_schema=schema,
                    max_output_tokens=MAX_OUTPUT_TOKENS["triage"],
                    pages=list(window),
                    ingest_mode=mode,
                )
        except ContextBudgetError as exc:
            if len(window) <= 1:
                log.error("triage: single page %s exceeds the pre-flight token guard", window)
                raise
            left, right = split_half(window)
            log.warning(
                "triage: window %s..%s too large (%s input tokens); halving", window[0], window[-1], exc.input_tokens
            )
            halves = await gather_all(run_window(left), run_window(right))
            return [p for half in halves for p in half]
        return normalize_window_pages(response_payload(response), window)

    windows = partition_windows(info.page_count, window_size)
    # Warm the provider's automatic prefix cache with one call before fanning out the rest.
    results = [await run_window(windows[0])] if windows else []
    results += await gather_all(*(run_window(w) for w in windows[1:]))
    pages = sorted((p for r in results for p in r), key=lambda p: p.page_number)
    kept = [p.page_number for p in pages if is_kept(p)]
    fallback_used = False
    if not kept:
        kept = await asyncio.to_thread(pdf_tools.find_hex_pages, pdf_path)
        fallback_used = True
        log.warning("triage: %s kept 0 pages; hex-pattern fallback kept %s", chip_id, kept)

    result = TriageResult(
        chip_id=chip_id,
        page_count=info.page_count,
        pages=pages,
        kept_pages=sorted(set(kept)),
        fallback_used=fallback_used,
    )
    write_model(checkpoint, result)
    return result
