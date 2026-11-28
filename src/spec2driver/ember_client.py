"""The ONLY module allowed to talk to the Meta Model API (spec 01 §2).

Every request goes: validate effort -> pre-flight token count (<= 195,000) -> budget reservation
-> ``responses.create`` (with retries) -> commit exact usage to the ledger (or release).
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import hashlib
import json
import random
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import openai

from spec2driver.config import ALLOWED_EFFORTS, MAX_OUTPUT_TOKENS, PREFLIGHT_MAX_INPUT_TOKENS, Settings
from spec2driver.ledger import BudgetExceededError, BudgetLedger, compute_cost_usd
from spec2driver.models import Effort, Stage, TraceRecord

# Hard limit published by Meta for muse-ember-1.0.
MAX_OUTPUT_TOKENS_LIMIT = 524_288
# The only keyword arguments ever sent to `responses.create`. Anything else is a bug.
ALLOWED_CREATE_KWARGS = frozenset(
    {"model", "input", "reasoning", "store", "max_output_tokens", "text", "prompt_cache_key"}
)
FORBIDDEN_CREATE_KWARGS = frozenset(
    {"stop", "logit_bias", "logprobs", "top_logprobs", "truncation", "temperature", "top_p",
     "prompt_cache_retention", "previous_response_id"}
)
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RETRIES = 4
BACKOFF_BASE_S = (1.0, 2.0, 4.0, 8.0)
MAX_RETRY_AFTER_S = 60.0
PREVIEW_CHARS = 400
INGEST_MODES = frozenset({"pdf", "png", "text"})
REQUEST_TIMEOUT = httpx.Timeout(600.0, connect=30.0)
PREFLIGHT_TIMEOUT = httpx.Timeout(60.0, connect=30.0)

_BASE64_RE = re.compile(r"data:[\w.+-]+/[\w.+-]+;base64,[A-Za-z0-9+/=\s]+")
_FENCE_RE = re.compile(r"^```[A-Za-z0-9_-]*\s*\n?(.*?)\n?\s*```$", re.DOTALL)


class ContextBudgetError(RuntimeError):
    """Pre-flight count exceeded 195,000 tokens. Callers must split the page batch and retry."""

    def __init__(self, input_tokens: int, limit: int = PREFLIGHT_MAX_INPUT_TOKENS):
        super().__init__(f"pre-flight input_tokens={input_tokens} exceeds limit {limit}; split the batch")
        self.input_tokens = int(input_tokens)
        self.limit = limit


class EmberAPIError(RuntimeError):
    """Non-retryable (or retries exhausted) failure talking to the Meta Model API."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class MissingAPIKeyError(EmberAPIError):
    """A live call was attempted without MODEL_API_KEY configured."""


class _RetryableHTTPError(EmberAPIError):
    def __init__(self, message: str, *, status_code: int | None, retry_after: float | None):
        super().__init__(message, status_code=status_code)
        self.retry_after = retry_after


@dataclass
class EmberUsage:
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    reasoning_tokens: int


@dataclass
class EmberResponse:
    call_id: str
    text: str
    parsed: dict[str, Any] | None
    usage: EmberUsage
    cost_usd: float
    latency_ms: int
    preflight_input_tokens: int
    trace: TraceRecord | None = None
    raw_usage: dict[str, Any] | None = None


# --------------------------------------------------------------------------- helpers


def validate_effort(effort: Any) -> str:
    if effort is None or not isinstance(effort, str) or not effort.strip():
        raise ValueError("reasoning effort is required (omitting it defaults to 'max'); pass one of "
                         f"{sorted(ALLOWED_EFFORTS)}")
    if effort == "none":
        raise ValueError("reasoning effort 'none' is unsupported by muse-ember-1.0 (HTTP 400)")
    if effort not in ALLOWED_EFFORTS:
        raise ValueError(f"invalid reasoning effort {effort!r}; expected one of {sorted(ALLOWED_EFFORTS)}")
    return effort


def parse_json_text(text: str) -> Any:
    """Parse model output as JSON, tolerating surrounding ```json fences and stray prose.

    Raises ``ValueError`` (``json.JSONDecodeError``) if no JSON value can be recovered.
    """
    s = (text or "").strip()
    m = _FENCE_RE.match(s)
    if m:
        s = m.group(1).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        start, end = s.find("{"), s.rfind("}")
        if start != -1 and end > start:
            return json.loads(s[start : end + 1])
        raise


def _truncate(s: str, limit: int = PREVIEW_CHARS) -> str:
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _scrub(text: str) -> str:
    return _BASE64_RE.sub("[base64 omitted]", text)


def summarize_input(input: Sequence[Any], limit: int = PREVIEW_CHARS) -> str:
    """Human-readable prompt preview. Media blocks are summarized; base64 never appears."""
    parts: list[str] = []
    for msg in input:
        if not isinstance(msg, dict):
            parts.append(f"[{type(msg).__name__}]")
            continue
        role = msg.get("role", "?")
        content = msg.get("content")
        blocks: list[str] = []
        if isinstance(content, str):
            blocks.append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    blocks.append(str(block))
                    continue
                btype = block.get("type", "?")
                if btype in ("input_text", "output_text", "text"):
                    blocks.append(str(block.get("text", "")))
                elif btype == "input_file":
                    blocks.append(f"[input_file {block.get('filename', '')}]".replace(" ]", "]"))
                else:
                    blocks.append(f"[{btype}]")
        parts.append(f"{role}: " + " ".join(blocks))
    return _truncate(_scrub(" | ".join(parts)), limit)


def _parse_retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    try:
        ms = headers.get("retry-after-ms")
        if ms is not None:
            return max(0.0, float(ms) / 1000.0)
        raw = headers.get("retry-after")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        return max(0.0, dt.timestamp() - time.time())


def _retry_info(exc: BaseException) -> tuple[bool, float | None]:
    """(is_retryable, retry_after_seconds)."""
    if isinstance(exc, BudgetExceededError | ContextBudgetError | MissingAPIKeyError):
        return False, None
    if isinstance(exc, _RetryableHTTPError):
        return True, exc.retry_after
    if isinstance(exc, openai.APIStatusError):
        if exc.status_code in RETRYABLE_STATUS:
            return True, _parse_retry_after(getattr(exc.response, "headers", None))
        return False, None
    if isinstance(exc, openai.APIConnectionError | httpx.TimeoutException | httpx.TransportError):
        return True, None
    if isinstance(exc, TimeoutError):
        return True, None
    return False, None


def _extract_input_tokens(payload: Any) -> int:
    value = payload.get("input_tokens") if isinstance(payload, dict) else getattr(payload, "input_tokens", None)
    if isinstance(value, bool) or not isinstance(value, int):
        raise EmberAPIError(f"count endpoint returned no integer input_tokens: {str(payload)[:200]!r}")
    return value


def _int_attr(obj: Any, name: str) -> int:
    if obj is None:
        return 0
    value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def extract_usage(response: Any) -> EmberUsage | None:
    """Exact billed usage from a Responses API object; ``None`` if the response carries no usage."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    in_details = usage.get("input_tokens_details") if isinstance(usage, dict) else getattr(
        usage, "input_tokens_details", None)
    out_details = usage.get("output_tokens_details") if isinstance(usage, dict) else getattr(
        usage, "output_tokens_details", None)
    return EmberUsage(
        input_tokens=_int_attr(usage, "input_tokens"),
        cached_tokens=_int_attr(in_details, "cached_tokens"),
        output_tokens=_int_attr(usage, "output_tokens"),
        reasoning_tokens=_int_attr(out_details, "reasoning_tokens"),
    )


def possibly_billed(exc: BaseException) -> bool:
    """True when the request may have reached the server and been billed despite the client-side failure."""
    if isinstance(exc, asyncio.CancelledError | KeyboardInterrupt | TimeoutError):
        return True
    if isinstance(exc, openai.APITimeoutError | openai.APIConnectionError | httpx.TimeoutException):
        return True
    return isinstance(exc, httpx.TransportError) and not isinstance(exc, httpx.ConnectError)


def prefix_cache_key(input: list[dict[str, Any]]) -> str | None:
    """Routing hint for Meta's automatic prefix cache (documented, routing-only: requests sharing a key land on
    the same backend; the hit itself still requires a byte-identical prefix). Derived ONLY from the static
    developer/system prefix message, so it is identical for every call sharing that prefix and never contains
    chip-specific data."""
    if not input or not isinstance(input[0], dict) or input[0].get("role") not in {"developer", "system"}:
        return None
    blob = json.dumps(input[0], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "s2d-" + hashlib.sha256(blob).hexdigest()[:24]


def raw_usage_dict(response: Any) -> dict[str, Any] | None:
    """Raw usage object as returned by the server (for diagnostics; never used for billing)."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    if isinstance(usage, dict):
        return usage
    dump = getattr(usage, "model_dump", None)
    try:
        return dump() if callable(dump) else None
    except Exception:
        return None


def _output_text(response: Any) -> str:
    try:
        text = getattr(response, "output_text", None)
    except Exception:
        text = None
    if isinstance(text, str):
        return text
    # Fallback: walk output[].content[].text
    chunks: list[str] = []
    for item in getattr(response, "output", None) or []:
        for c in getattr(item, "content", None) or []:
            t = getattr(c, "text", None)
            if isinstance(t, str):
                chunks.append(t)
    return "".join(chunks)


def _default_jitter(base: float) -> float:
    return base + random.uniform(0.0, base * 0.25)


# --------------------------------------------------------------------------- client


class EmberClient:
    def __init__(
        self,
        settings: Settings,
        ledger: BudgetLedger,
        *,
        openai_client: Any | None = None,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        jitter: Callable[[float], float] = _default_jitter,
        warm_wait_s: float = 120.0,
    ):
        self.settings = settings
        self.ledger = ledger
        self._openai = openai_client
        self._owns_http = http_client is None
        self._http = http_client if http_client is not None else httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
        self._sleep = sleep
        self._jitter = jitter
        self._count_accepts_text: bool | None = None
        # Cache warm-up gate: the first call for each static prefix runs alone so it writes the server-side
        # prefix cache; concurrent siblings sharing that prefix wait for it, then read the cache.
        self._prefix_warm: dict[str, asyncio.Event] = {}
        self.warm_wait_s = warm_wait_s

    # ------------------------------------------------------------------ plumbing

    def _api_key(self) -> str:
        key = self.settings.model_api_key
        if not key:
            raise MissingAPIKeyError(
                "MODEL_API_KEY is not configured (set it in the environment or <repo>/.env); "
                "refusing to make a live Meta Model API call"
            )
        return key

    def _get_openai(self) -> Any:
        if self._openai is None:
            self._openai = openai.AsyncOpenAI(
                base_url=self.settings.base_url,
                api_key=self._api_key(),  # never None: the SDK would fall back to OPENAI_API_KEY
                http_client=self._http,
                max_retries=0,  # retries are governed by _with_retries only
                timeout=REQUEST_TIMEOUT,
            )
        return self._openai

    async def _with_retries(self, op: Callable[[], Awaitable[Any]]) -> Any:
        attempt = 0
        while True:
            try:
                return await op()
            except Exception as exc:
                retryable, retry_after = _retry_info(exc)
                if not retryable or attempt >= MAX_RETRIES:
                    raise
                base = BACKOFF_BASE_S[min(attempt, len(BACKOFF_BASE_S) - 1)]
                delay = self._jitter(base)
                if retry_after is not None:
                    delay = max(delay, min(retry_after, MAX_RETRY_AFTER_S))
                attempt += 1
                await self._sleep(delay)

    async def _post_count(self, body: dict[str, Any]) -> httpx.Response:
        url = self.settings.base_url.rstrip("/") + "/responses/input_tokens"
        headers = {"Authorization": f"Bearer {self._api_key()}", "Content-Type": "application/json"}
        resp = await self._http.post(url, json=body, headers=headers, timeout=PREFLIGHT_TIMEOUT)
        if resp.status_code in RETRYABLE_STATUS:
            raise _RetryableHTTPError(
                f"count endpoint HTTP {resp.status_code}",
                status_code=resp.status_code,
                retry_after=_parse_retry_after(resp.headers),
            )
        return resp

    # ------------------------------------------------------------------ public API

    async def count_input_tokens(self, *, input: list[dict[str, Any]], text: dict[str, Any] | None = None) -> int:
        """Free pre-flight count via ``POST {base_url}/responses/input_tokens``."""
        self._api_key()
        body: dict[str, Any] = {"model": self.settings.model, "input": input}
        send_text = text is not None and self._count_accepts_text is not False
        if send_text:
            body["text"] = text
        resp = await self._with_retries(lambda: self._post_count(body))
        if resp.status_code == 400 and send_text:
            # Count endpoint rejected `text`: fall back once to {model, input} and remember.
            body = {"model": self.settings.model, "input": input}
            resp = await self._with_retries(lambda: self._post_count(body))
            if resp.status_code < 400:
                self._count_accepts_text = False
        elif send_text and resp.status_code < 400:
            self._count_accepts_text = True
        if resp.status_code >= 400:
            raise EmberAPIError(
                f"count endpoint HTTP {resp.status_code}: {_truncate(resp.text, 300)}", status_code=resp.status_code
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise EmberAPIError(f"count endpoint returned non-JSON: {_truncate(resp.text, 200)!r}") from exc
        return _extract_input_tokens(payload)

    def build_create_kwargs(
        self,
        *,
        effort: str,
        input: list[dict[str, Any]],
        max_output_tokens: int,
        text: dict[str, Any] | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self.settings.model,
            "input": input,
            "reasoning": {"effort": effort, "summary": "concise"},
            "store": False,
            "max_output_tokens": max_output_tokens,
        }
        if text is not None:
            kwargs["text"] = text
        cache_key = prefix_cache_key(input)
        if cache_key is not None:
            kwargs["prompt_cache_key"] = cache_key
        extra = set(kwargs) - ALLOWED_CREATE_KWARGS
        if extra or set(kwargs) & FORBIDDEN_CREATE_KWARGS:
            raise AssertionError(f"refusing to send unsupported parameters to responses.create: {sorted(extra)}")
        return kwargs

    async def create_response(
        self,
        *,
        chip_id: str,
        stage: Stage,
        effort: Effort,
        input: list[dict[str, Any]],
        schema_name: str | None = None,
        json_schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None,
        pages: Iterable[int] = (),
        ingest_mode: str = "png",
    ) -> EmberResponse:
        effort = validate_effort(effort)  # type: ignore[assignment]
        if stage not in MAX_OUTPUT_TOKENS:
            raise ValueError(f"unknown stage {stage!r}; expected one of {sorted(MAX_OUTPUT_TOKENS)}")
        if ingest_mode not in INGEST_MODES:
            raise ValueError(f"ingest_mode must be one of {sorted(INGEST_MODES)}, got {ingest_mode!r}")
        if not isinstance(input, list) or not input:
            raise ValueError("input must be a non-empty list of Responses API messages")
        max_out = MAX_OUTPUT_TOKENS[stage] if max_output_tokens is None else int(max_output_tokens)
        if not 0 < max_out <= MAX_OUTPUT_TOKENS_LIMIT:
            raise ValueError(f"max_output_tokens must be in 1..{MAX_OUTPUT_TOKENS_LIMIT}, got {max_out}")
        pages = list(pages)
        if not all(isinstance(p, int) and not isinstance(p, bool) and p >= 1 for p in pages):
            # Validated up front: an invalid trace record discovered after billing would be lost.
            raise ValueError(f"pages must be 1-based integers >= 1, got {pages!r}")
        text: dict[str, Any] | None = None
        if json_schema is not None:
            text = {"format": {"type": "json_schema", "name": schema_name or "structured_output",
                               "schema": json_schema, "strict": False}}
        kwargs = self.build_create_kwargs(effort=effort, input=input, max_output_tokens=max_out, text=text)

        cache_key = kwargs.get("prompt_cache_key")
        warm_event: asyncio.Event | None = None
        if cache_key is not None:
            existing = self._prefix_warm.get(cache_key)
            if existing is None:
                warm_event = self._prefix_warm[cache_key] = asyncio.Event()
            elif not existing.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(existing.wait(), timeout=self.warm_wait_s)
        try:
            return await self._create_response_inner(
                kwargs=kwargs, text=text, input=input, chip_id=chip_id, stage=stage, effort=effort,
                ingest_mode=ingest_mode, pages=pages, max_out=max_out, json_schema=json_schema,
            )
        finally:
            if warm_event is not None:
                warm_event.set()

    async def _create_response_inner(
        self, *, kwargs: dict[str, Any], text: dict[str, Any] | None, input: list[dict[str, Any]], chip_id: str,
        stage: str, effort: str, ingest_mode: str, pages: list[int], max_out: int,
        json_schema: dict[str, Any] | None,
    ) -> EmberResponse:
        prompt_preview = summarize_input(input)
        # 1. Free pre-flight count. Over the limit -> no reservation, no create call.
        preflight = await self.count_input_tokens(input=input, text=text)
        if preflight > PREFLIGHT_MAX_INPUT_TOKENS:
            raise ContextBudgetError(preflight)

        # 2. Conservative reservation: all input uncached + the full output allowance.
        estimate = compute_cost_usd(preflight, 0, max_out)
        reservation_id = self.ledger.reserve_budget(chip_id=chip_id, stage=stage, estimated_cost_usd=estimate)

        common = {
            "chip_id": chip_id, "stage": stage, "model": self.settings.model, "reasoning_effort": effort,
            "ingest_mode": ingest_mode, "pages": pages, "preflight_input_tokens": preflight,
            "prompt_preview": prompt_preview,
        }

        # 3. The billed call (reservation held across retries; released/recorded on any failure).
        t0 = time.monotonic()
        try:
            client = self._get_openai()
            response = await self._with_retries(lambda: client.responses.create(**kwargs))
        except BaseException as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            # A timeout / dropped connection / cancellation may still have been billed server-side, so charge
            # the conservative reservation estimate (never under-count). Definite rejections record $0.
            maybe_billed = possibly_billed(exc)
            charged_in, charged_out = (preflight, max_out) if maybe_billed else (0, 0)
            note = " [charged conservative estimate: request may have been billed]" if maybe_billed else ""
            try:
                self.ledger.commit_call(
                    reservation_id, **common, input_tokens=charged_in, cached_tokens=0, output_tokens=charged_out,
                    reasoning_tokens=0, latency_ms=latency_ms, status="error",
                    response_preview=_truncate(_scrub(f"{type(exc).__name__}: {exc}{note}")),
                )
            except Exception:
                self.ledger.release_reservation(reservation_id)
            raise
        latency_ms = int((time.monotonic() - t0) * 1000)

        # 4. Commit exact usage BEFORE anything else that could fail (the call is already billed).
        usage = extract_usage(response)
        if usage is None:
            # No usage reported: charge the conservative estimate rather than under-count spend.
            usage = EmberUsage(input_tokens=preflight, cached_tokens=0, output_tokens=max_out, reasoning_tokens=0)
        out_text = _output_text(response)
        trace = self.ledger.commit_call(
            reservation_id, **common, input_tokens=usage.input_tokens, cached_tokens=usage.cached_tokens,
            output_tokens=usage.output_tokens, reasoning_tokens=usage.reasoning_tokens,
            latency_ms=latency_ms, status="ok", response_preview=_truncate(_scrub(out_text)),
        )

        # 5. Parse structured output (failure -> parsed=None; callers validate with Pydantic).
        parsed: dict[str, Any] | None = None
        if json_schema is not None:
            try:
                value = parse_json_text(out_text)
            except ValueError:
                value = None
            parsed = value if isinstance(value, dict) else None

        return EmberResponse(
            call_id=reservation_id,
            text=out_text,
            parsed=parsed,
            usage=EmberUsage(  # as billed (cached clamped to input)
                input_tokens=trace.input_tokens,
                cached_tokens=trace.cached_tokens,
                output_tokens=trace.output_tokens,
                reasoning_tokens=trace.reasoning_tokens,
            ),
            cost_usd=trace.cost_usd,
            latency_ms=latency_ms,
            preflight_input_tokens=preflight,
            trace=trace,
            raw_usage=raw_usage_dict(response),
        )

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> EmberClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
