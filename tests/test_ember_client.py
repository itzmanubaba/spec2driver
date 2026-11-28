"""Fully mocked EmberClient tests. httpx.MockTransport means no socket is ever opened."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import openai
import pytest

from spec2driver.config import MAX_OUTPUT_TOKENS, Settings
from spec2driver.ember_client import (
    ALLOWED_CREATE_KWARGS,
    FORBIDDEN_CREATE_KWARGS,
    ContextBudgetError,
    EmberAPIError,
    EmberClient,
    MissingAPIKeyError,
    parse_json_text,
    summarize_input,
)
from spec2driver.ledger import BudgetExceededError, BudgetLedger, compute_cost_usd

BASE64_BLOB = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="

INPUT = [
    {"role": "developer", "content": [{"type": "input_text", "text": "STATIC PREFIX: extract registers"}]},
    {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "chip bme280 pages 27-28"},
            {"type": "input_image", "image_url": f"data:image/png;base64,{BASE64_BLOB}"},
            {"type": "input_file", "filename": "slice.pdf", "file_data": f"data:application/pdf;base64,{BASE64_BLOB}"},
        ],
    },
]


def response_json(text: str = '{"ok": true}', *, inp: int = 1200, cached: int = 1000, out: int = 300,
                  reasoning: int = 120) -> dict[str, Any]:
    return {
        "id": "resp_123",
        "object": "response",
        "created_at": 0,
        "model": "muse-ember-1.0",
        "status": "completed",
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "output": [
            {
                "type": "message",
                "id": "msg_1",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "usage": {
            "input_tokens": inp,
            "input_tokens_details": {"cached_tokens": cached},
            "output_tokens": out,
            "output_tokens_details": {"reasoning_tokens": reasoning},
            "total_tokens": inp + out,
        },
    }


class FakeAPI:
    """Routes MockTransport requests; records every request body."""

    def __init__(self, *, count: int = 1200, create: list[httpx.Response | Callable[[], httpx.Response]] | None = None,
                 count_responses: list[httpx.Response] | None = None):
        self.count = count
        self.create_queue = list(create or [])
        self.count_queue = list(count_responses or [])
        self.count_bodies: list[dict[str, Any]] = []
        self.create_bodies: list[dict[str, Any]] = []
        self.headers: list[httpx.Headers] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.meta.ai"
        self.headers.append(request.headers)
        body = json.loads(request.content)
        if request.url.path == "/v1/responses/input_tokens":
            self.count_bodies.append(body)
            if self.count_queue:
                return self.count_queue.pop(0)
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": self.count})
        if request.url.path == "/v1/responses":
            self.create_bodies.append(body)
            item = self.create_queue.pop(0) if self.create_queue else httpx.Response(200, json=response_json())
            if isinstance(item, httpx.Response):
                return item
            return item()
        return httpx.Response(404, json={"error": "unexpected path"})


@pytest.fixture
def settings(tmp_path: Path):
    # Built directly: no environment or .env file is consulted.
    return Settings(repo_root=tmp_path, model_api_key="test-key-not-real", hard_cap_usd=8.50,
                    ingest_mode="png", cargo_target_dir=tmp_path / "target")


@pytest.fixture
def ledger(tmp_path: Path) -> BudgetLedger:
    return BudgetLedger(tmp_path / "ledger.db", tmp_path / "trace.jsonl", hard_cap_usd=8.50)


class Harness:
    def __init__(self, settings, ledger, api: FakeAPI):
        self.api = api
        self.sleeps: list[float] = []

        async def fake_sleep(d: float) -> None:
            self.sleeps.append(d)

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
        self.client = EmberClient(settings, ledger, http_client=self.http, sleep=fake_sleep)


@pytest.fixture
def make(settings, ledger):
    harnesses: list[Harness] = []

    def _make(api: FakeAPI | None = None, **overrides) -> Harness:
        h = Harness(replace(settings, **overrides) if overrides else settings, ledger, api or FakeAPI())
        harnesses.append(h)
        return h

    yield _make


async def _call(h: Harness, **kw):
    params = {"chip_id": "bme280", "stage": "extract", "effort": "low", "input": INPUT, "pages": [27, 28]}
    params.update(kw)
    return await h.client.create_response(**params)


# ----------------------------------------------------------------------------- effort validation


@pytest.mark.parametrize("effort", [None, "", "  ", "none", "None", "ultra", "MAX"])
async def test_rejects_missing_or_bad_effort(make, effort):
    h = make()
    with pytest.raises(ValueError):
        await _call(h, effort=effort)
    assert h.api.count_bodies == [] and h.api.create_bodies == []


# ----------------------------------------------------------------------------- happy path


async def test_exact_request_body_and_commit(make, ledger, tmp_path):
    h = make()
    resp = await _call(h)
    body = h.api.create_bodies[0]
    assert set(body) <= ALLOWED_CREATE_KWARGS
    assert not set(body) & FORBIDDEN_CREATE_KWARGS
    assert body["reasoning"] == {"effort": "low", "summary": "concise"}
    assert body["store"] is False
    assert body["model"] == "muse-ember-1.0"
    assert body["max_output_tokens"] == MAX_OUTPUT_TOKENS["extract"]
    assert "text" not in body
    assert body["input"] == INPUT
    assert h.api.count_bodies[0] == {"model": "muse-ember-1.0", "input": INPUT}
    assert all(hd["authorization"] == "Bearer test-key-not-real" for hd in h.api.headers)

    assert resp.preflight_input_tokens == 1200
    assert resp.usage.input_tokens == 1200 and resp.usage.cached_tokens == 1000
    assert resp.usage.output_tokens == 300 and resp.usage.reasoning_tokens == 120
    assert resp.cost_usd == pytest.approx(compute_cost_usd(1200, 1000, 300))
    assert resp.parsed is None and resp.text == '{"ok": true}'
    assert ledger.total_spent_usd() == pytest.approx(resp.cost_usd)
    assert ledger.pending_reservations() == 0
    rec = json.loads((tmp_path / "trace.jsonl").read_text().splitlines()[0])
    assert rec["call_id"] == resp.call_id and rec["status"] == "ok" and rec["pages"] == [27, 28]
    assert rec["reasoning_effort"] == "low"


async def test_structured_output_and_fences(make):
    schema = {"type": "object", "properties": {"pages": {"type": "array"}}}
    api = FakeAPI(create=[httpx.Response(200, json=response_json('```json\n{"pages": [1, 2]}\n```'))])
    h = make(api)
    resp = await _call(h, stage="triage", effort="minimal", schema_name="TriageWindowResult", json_schema=schema)
    body = api.create_bodies[0]
    assert body["text"] == {"format": {"type": "json_schema", "name": "TriageWindowResult",
                                       "schema": schema, "strict": False}}
    assert body["max_output_tokens"] == MAX_OUTPUT_TOKENS["triage"]
    assert api.count_bodies[0]["text"] == body["text"]
    assert resp.parsed == {"pages": [1, 2]}


async def test_unparseable_json_still_billed(make, ledger):
    api = FakeAPI(create=[httpx.Response(200, json=response_json("sorry, no json here"))])
    h = make(api)
    resp = await _call(h, schema_name="X", json_schema={"type": "object"})
    assert resp.parsed is None
    assert ledger.total_spent_usd() == pytest.approx(resp.cost_usd) and resp.cost_usd > 0


def test_parse_json_text():
    assert parse_json_text('{"a": 1}') == {"a": 1}
    assert parse_json_text('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_text('```\n{"a": [1]}\n```') == {"a": [1]}
    assert parse_json_text('Here you go:\n{"a": 2}\nthanks') == {"a": 2}
    with pytest.raises(ValueError):
        parse_json_text("nothing")


async def test_count_endpoint_rejects_text_falls_back(make):
    api = FakeAPI(count_responses=[httpx.Response(400, json={"error": "text not supported"})])
    h = make(api)
    await _call(h, schema_name="X", json_schema={"type": "object"})
    assert "text" in api.count_bodies[0] and "text" not in api.count_bodies[1]
    assert "text" in api.create_bodies[0]
    # remembered: next call does not send `text` to the count endpoint at all
    await _call(h, schema_name="X", json_schema={"type": "object"})
    assert len(api.count_bodies) == 3 and "text" not in api.count_bodies[2]


async def test_count_shape_object_with_attribute(make):
    from spec2driver.ember_client import _extract_input_tokens

    class Obj:
        input_tokens = 42

    assert _extract_input_tokens(Obj()) == 42
    assert _extract_input_tokens({"input_tokens": 7}) == 7
    with pytest.raises(EmberAPIError):
        _extract_input_tokens({"tokens": 7})


# ----------------------------------------------------------------------------- guards


async def test_preflight_over_limit_raises_without_create_or_reservation(make, ledger, tmp_path):
    h = make(FakeAPI(count=195_001))
    with pytest.raises(ContextBudgetError) as ei:
        await _call(h)
    assert ei.value.input_tokens == 195_001
    assert h.api.create_bodies == []
    assert ledger.pending_reservations() == 0 and ledger.total_spent_usd() == 0
    assert not (tmp_path / "trace.jsonl").exists()


async def test_preflight_at_limit_allowed(make):
    h = make(FakeAPI(count=195_000))
    await _call(h)
    assert len(h.api.create_bodies) == 1


async def test_budget_exceeded_blocks_create(make, tmp_path, settings):
    small = BudgetLedger(tmp_path / "small.db", tmp_path / "small.jsonl", hard_cap_usd=0.001)
    api = FakeAPI(count=1200)
    http = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    client = EmberClient(settings, small, http_client=http)
    # estimate = 1200 in + 16384 out ~= $0.0083 > $0.001 cap
    with pytest.raises(BudgetExceededError):
        await client.create_response(chip_id="x", stage="extract", effort="low", input=INPUT)
    assert api.create_bodies == []
    assert small.pending_reservations() == 0


async def test_invalid_pages_rejected_before_any_request(make, ledger, tmp_path):
    h = make()
    with pytest.raises(ValueError):
        await _call(h, pages=[0])
    assert h.api.count_bodies == [] and h.api.create_bodies == []
    assert ledger.pending_reservations() == 0
    assert not (tmp_path / "trace.jsonl").exists()


async def test_missing_api_key_raises_clearly(make):
    h = make(model_api_key=None)
    with pytest.raises(MissingAPIKeyError):
        await _call(h)
    assert h.api.count_bodies == [] and h.api.create_bodies == []


def test_kwargs_allowlist_enforced(make):
    h = make()
    kw = h.client.build_create_kwargs(effort="xhigh", input=INPUT, max_output_tokens=10, text=None)
    expected = {"model", "input", "reasoning", "store", "max_output_tokens"}
    if INPUT and INPUT[0].get("role") in {"developer", "system"}:
        expected.add("prompt_cache_key")
    assert set(kw) == expected
    assert ALLOWED_CREATE_KWARGS.isdisjoint(FORBIDDEN_CREATE_KWARGS)
    assert "prompt_cache_retention" in FORBIDDEN_CREATE_KWARGS


# ----------------------------------------------------------------------------- retries


async def test_retry_on_429_then_success(make, ledger):
    api = FakeAPI(create=[
        httpx.Response(429, headers={"retry-after": "3"}, json={"error": {"message": "slow down"}}),
        httpx.Response(503, json={"error": {"message": "unavailable"}}),
        httpx.Response(200, json=response_json()),
    ])
    h = make(api)
    resp = await _call(h)
    assert len(api.create_bodies) == 3
    assert len(h.sleeps) == 2
    assert h.sleeps[0] >= 3.0  # Retry-After honored
    assert 2.0 <= h.sleeps[1] <= 2.5  # second backoff step, jittered
    assert ledger.pending_reservations() == 0
    assert ledger.summary()["calls"] == 1
    assert ledger.total_spent_usd() == pytest.approx(resp.cost_usd)


async def test_retry_on_connection_error(make, ledger):
    def boom() -> httpx.Response:
        raise httpx.ConnectError("refused")

    api = FakeAPI(create=[boom, httpx.Response(200, json=response_json())])
    h = make(api)
    await _call(h)
    assert len(api.create_bodies) == 2 and len(h.sleeps) == 1
    assert ledger.pending_reservations() == 0


async def test_no_retry_on_400_and_reservation_released(make, ledger, tmp_path):
    api = FakeAPI(create=[httpx.Response(400, json={"error": {"message": "bad effort"}})])
    h = make(api)
    with pytest.raises(openai.BadRequestError):
        await _call(h)
    assert len(api.create_bodies) == 1 and h.sleeps == []
    assert ledger.pending_reservations() == 0
    assert ledger.total_spent_usd() == 0
    rec = json.loads((tmp_path / "trace.jsonl").read_text().splitlines()[-1])
    assert rec["status"] == "error" and rec["cost_usd"] == 0 and rec["input_tokens"] == 0


async def test_retries_exhausted(make, ledger):
    api = FakeAPI(create=[httpx.Response(500, json={"error": {"message": "x"}}) for _ in range(6)])
    h = make(api)
    with pytest.raises(openai.InternalServerError):
        await _call(h)
    assert len(api.create_bodies) == 5  # 1 + 4 retries
    assert len(h.sleeps) == 4
    for got, base in zip(h.sleeps, (1, 2, 4, 8), strict=True):
        assert base <= got <= base * 1.25
    assert ledger.pending_reservations() == 0 and ledger.total_spent_usd() == 0
    assert ledger.summary()["error_calls"] == 1


async def test_count_endpoint_retries_429(make):
    api = FakeAPI(count_responses=[httpx.Response(429), httpx.Response(502)])
    h = make(api)
    await _call(h)
    assert len(api.count_bodies) == 3 and len(h.sleeps) == 2


async def test_count_endpoint_400_not_retried(make):
    api = FakeAPI(count_responses=[httpx.Response(400, json={"error": "bad"})])
    h = make(api)
    with pytest.raises(EmberAPIError):
        await _call(h)
    assert len(api.count_bodies) == 1 and api.create_bodies == [] and h.sleeps == []


# ----------------------------------------------------------------------------- previews


async def test_previews_have_no_base64(make, tmp_path):
    h = make(FakeAPI(create=[httpx.Response(200, json=response_json("x" * 5000))]))
    await _call(h)
    rec = json.loads((tmp_path / "trace.jsonl").read_text().splitlines()[0])
    assert BASE64_BLOB[:20] not in rec["prompt_preview"]
    assert "base64" not in rec["prompt_preview"]
    assert "[input_image]" in rec["prompt_preview"]
    assert "[input_file slice.pdf]" in rec["prompt_preview"]
    assert len(rec["prompt_preview"]) <= 400
    assert len(rec["response_preview"]) <= 400


def test_summarize_input_scrubs_inline_base64_and_truncates():
    msg = [{"role": "user", "content": [{"type": "input_text", "text": f"see data:image/png;base64,{BASE64_BLOB}"}]}]
    out = summarize_input(msg)
    assert BASE64_BLOB[:20] not in out and "[base64 omitted]" in out
    long = [{"role": "developer", "content": "y" * 10_000}]
    assert len(summarize_input(long)) <= 400


async def test_aclose_does_not_close_injected_client(make):
    h = make()
    await h.client.aclose()
    assert not h.http.is_closed
    await h.http.aclose()


def test_prefix_cache_key_static_and_prefix_only() -> None:
    from spec2driver.ember_client import prefix_cache_key
    from spec2driver.prompts import build_extraction_prefix, build_triage_prefix

    def user(t: str) -> dict:
        return {"role": "user", "content": [{"type": "input_text", "text": t}]}

    a = prefix_cache_key([build_extraction_prefix(), user("chip bme280 pages 27-30")])
    b = prefix_cache_key([build_extraction_prefix(), user("chip ina219 pages 19-23")])
    c = prefix_cache_key([build_triage_prefix(), user("chip bme280")])
    assert a == b and a != c and a is not None and a.startswith("s2d-")
    assert "bme280" not in a
    assert prefix_cache_key([user("no prefix")]) is None


def test_possibly_billed_classification() -> None:
    import asyncio as _asyncio

    import httpx as _httpx

    from spec2driver.ember_client import possibly_billed

    req = _httpx.Request("POST", "https://api.meta.ai/v1/responses")
    assert possibly_billed(_asyncio.CancelledError())
    assert possibly_billed(_httpx.ReadTimeout("t", request=req))
    assert possibly_billed(openai.APITimeoutError(request=req))
    assert not possibly_billed(_httpx.ConnectError("refused", request=req))
    assert not possibly_billed(ValueError("bad"))


async def test_prefix_warm_gate_serializes_first_call(make) -> None:
    import asyncio as _asyncio

    from spec2driver.prompts import build_extraction_prefix

    h = make()
    events: list[str] = []

    async def fake_inner(**kw):
        tag = kw["chip_id"]
        events.append(f"start:{tag}")
        await _asyncio.sleep(0.05 if tag == "first" else 0.0)
        events.append(f"end:{tag}")
        return tag

    h.client._create_response_inner = fake_inner  # type: ignore[method-assign]

    def call(tag: str):
        return h.client.create_response(
            chip_id=tag, stage="extract", effort="low", pages=[1], ingest_mode="png",
            input=[build_extraction_prefix(), {"role": "user", "content": [{"type": "input_text", "text": tag}]}],
        )

    first = _asyncio.create_task(call("first"))
    await _asyncio.sleep(0)
    rest = await _asyncio.gather(call("a"), call("b"))
    assert await first == "first" and rest == ["a", "b"]
    assert events.index("end:first") < events.index("start:a")
    assert events.index("end:first") < events.index("start:b")
