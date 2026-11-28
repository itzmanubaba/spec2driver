"""Offline fake of `spec2driver.ember_client.EmberClient` (contract: docs/INTERFACES.md).

Mirrors the real client's caller-visible behaviour: explicit-effort validation, a pre-flight token count
(`count_input_tokens`) and `ContextBudgetError(input_tokens)` when the count exceeds the 195K guard, without
ever touching the network. Responses are produced by a `responder(call)` callback that answers as a pure
function of the call (e.g. of `call["pages"]`), so concurrent windows/chunks stay deterministic.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pymupdf

from spec2driver.config import ALLOWED_EFFORTS, PREFLIGHT_MAX_INPUT_TOKENS
from spec2driver.ember_client import ContextBudgetError


@dataclass
class FakeUsage:
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    reasoning_tokens: int


@dataclass
class FakeResponse:
    call_id: str
    text: str
    parsed: dict[str, Any] | None
    usage: FakeUsage
    cost_usd: float
    latency_ms: int
    preflight_input_tokens: int


Responder = Callable[[dict[str, Any]], Any]


class FakeEmberClient:
    def __init__(
        self,
        responder: Responder | None = None,
        *,
        tokens_per_page: int = 1_500,
        max_input_tokens: int = PREFLIGHT_MAX_INPUT_TOKENS,
        return_text_only: bool = False,
    ) -> None:
        self.responder = responder or (lambda call: {})
        self.tokens_per_page = tokens_per_page
        self.max_input_tokens = max_input_tokens
        self.return_text_only = return_text_only
        self.calls: list[dict[str, Any]] = []  # accepted calls (passed pre-flight)
        self.rejected: list[dict[str, Any]] = []  # calls rejected with ContextBudgetError
        self.in_flight = 0
        self.max_in_flight = 0
        self._ids = itertools.count(1)

    async def count_input_tokens(self, *, input: list[dict[str, Any]], text: dict | None = None) -> int:
        total = 0
        for message in input:
            for block in message["content"]:
                kind = block["type"]
                if kind == "input_text":
                    total += len(block["text"]) // 4
                elif kind == "input_image":
                    total += self.tokens_per_page
                elif kind == "input_file":
                    raw = base64.b64decode(block["file_data"].split(",", 1)[1])
                    with pymupdf.open(stream=raw, filetype="pdf") as doc:
                        total += self.tokens_per_page * doc.page_count
        return total

    async def create_response(
        self,
        *,
        chip_id: str,
        stage: str,
        effort: str,
        input: list[dict[str, Any]],
        schema_name: str | None = None,
        json_schema: dict | None = None,
        max_output_tokens: int | None = None,
        pages: Any = (),
        ingest_mode: str = "png",
    ) -> FakeResponse:
        if not effort or effort == "none" or effort not in ALLOWED_EFFORTS:
            raise ValueError(f"invalid reasoning effort {effort!r}")
        call = {
            "chip_id": chip_id,
            "stage": stage,
            "effort": effort,
            "input": input,
            "schema_name": schema_name,
            "json_schema": json_schema,
            "max_output_tokens": max_output_tokens,
            "pages": list(pages),
            "ingest_mode": ingest_mode,
        }
        preflight = await self.count_input_tokens(input=input)
        call["preflight_input_tokens"] = preflight
        if preflight > self.max_input_tokens:
            self.rejected.append(call)
            raise ContextBudgetError(preflight)
        self.calls.append(call)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)  # let siblings interleave, like real network I/O
            result = self.responder(call)
        finally:
            self.in_flight -= 1
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, str):
            text, parsed = result, None
        else:
            text = json.dumps(result)
            parsed = None if self.return_text_only else result
        return FakeResponse(
            call_id=f"fake-{next(self._ids)}",
            text=text,
            parsed=parsed,
            usage=FakeUsage(input_tokens=preflight, cached_tokens=0, output_tokens=len(text) // 4, reasoning_tokens=0),
            cost_usd=0.0,
            latency_ms=1,
            preflight_input_tokens=preflight,
        )


# --------------------------------------------------------------------------- synthetic datasheet PDFs

FILLER = "Typical performance characteristics. Supply current versus temperature graph."


def make_pdf(path: Any, page_texts: list[str]) -> Any:
    """Write a Letter-size PDF with one text page per entry (empty string -> blank page)."""
    with pymupdf.open() as doc:
        for text in page_texts:
            page = doc.new_page(width=612, height=792)
            if text:
                page.insert_text((72, 72), text, fontsize=11)
        doc.save(path)
    return path


def datasheet_texts(page_count: int = 30) -> list[str]:
    """Pages 5-6: register tables (contain 0x hex), 7: I2C bus page (contains 0x76), rest filler."""
    texts = [f"Page body {i}. {FILLER}" for i in range(1, page_count + 1)]
    texts[4] = "Register map summary\nID 0xD0 R 0x60\nCTRL_MEAS 0xF4 R/W 0x00"
    texts[5] = "CTRL_MEAS bit table\nbits 7:5 osrs_t\nbits 1:0 mode"
    texts[6] = "I2C interface: slave address 0x76 or 0x77 depending on SDO"
    texts[5] += "\nregister 0xF4"
    return texts
