"""Execute NextDNS API requests through the current server's access-controlled client.

SPDX-License-Identifier: MIT

``api_request_payload()`` is the single boundary that converts raised transport
and ACL failures into typed tool payloads. Internal callers retain exceptions,
including for upstream error documents returned with 2xx. ADR 0010 owns the
transport, payload, and fail-closed routing contracts.

Call sites resolve helpers as module globals so tests can replace them.
"""

import asyncio
import logging
import re
import zlib
from collections.abc import AsyncIterator, Iterator
from contextlib import suppress
from typing import Any

import httpx

from . import clients
from .clients import AccessDeniedError, log_safe_error, redacted
from .config import current_server_config, get_rest_max_response_bytes
from .errors import (
    ErrorCode,
    NextDNSAuthError,
    NextDNSError,
    NextDNSRateLimitError,
    NextDNSResponseTooLargeError,
    NextDNSServerError,
    error_payload,
    has_upstream_error,
    http_error_payload,
    response_body_text,
)
from .payload import has_error_field

logger = logging.getLogger(__name__)

MAX_SERIES_RESPONSE_BYTES = 512_000

# A max_response_bytes parameter alone does not prove that a transport enforces the cap.
RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE = "enforces_response_cap"


def access_denied_payload(code: str, message: str, profile_id: str) -> dict[str, Any]:
    """Build the standardized error payload for an access denial.

    The one builder for every denial the server reports, from either door: the
    transport's (``access_denied_payload_for`` wraps the raised
    ``AccessDeniedError``) and the DoH tool's gate, which enforces the same
    read rule without an exception in hand. Carries the typed denial ``code``
    (``read_access_denied`` / ``write_access_denied`` / ``access_denied``), the
    full denial reason in ``error``, the denied ``profile_id``, and a nominal
    ``status_code`` of 403 for caller compatibility.
    """
    payload = error_payload(code, message, status_code=403)
    payload["profile_id"] = profile_id
    return payload


def access_denied_payload_for(exc: AccessDeniedError) -> dict[str, Any]:
    """The standardized denial payload for a raised :class:`AccessDeniedError`.

    A refusal that carries its own payload (the collection-create refusal,
    whose contract predates the typed 403 denial) is passed through instead of
    being restyled as a profile denial.
    """
    if exc.payload is not None:
        return dict(exc.payload)
    return access_denied_payload(exc.code, exc.message, exc.profile_id)


def _handle_api_error(e: NextDNSError) -> dict[str, Any]:
    """Routes a raised failure to the payload that describes it: an httpx cause
    or a carried response becomes an HTTP payload; anything else stays an
    ``internal_error`` rather than inventing a status the caller cannot trust."""
    cause = getattr(e, "__cause__", None)
    if cause is not None and isinstance(cause, httpx.HTTPError):
        return http_error_payload(str(e), cause)
    if getattr(e, "response", None) is not None:
        return http_error_payload(str(e), e)
    return error_payload(ErrorCode.INTERNAL_ERROR, str(e))


async def _api_request(
    method: str,
    url: str,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    max_response_bytes: int | None = None,
    content: bytes | None = None,
) -> dict[str, Any]:
    """Make an HTTP request through the access-controlled client and return JSON.

    Every failure is raised as a typed exception: an ACL denial raises the
    original ``AccessDeniedError`` (with its denial code and profile id), and
    all other failures raise a ``NextDNSError`` subclass with status_code and
    response_body attributes, so callers can implement retry-with-backoff for
    429 or circuit-breaking for 5xx. Callers that want payloads await
    ``api_request_payload``, where the denial becomes
    ``{"error": ..., "code": "read_access_denied" | "write_access_denied" | "access_denied", "status_code": 403, ...}``.
    ``NextDNSError`` is the base exception, with subclasses ``NextDNSAuthError`` (401/403),
    ``NextDNSRateLimitError`` (429), and ``NextDNSServerError`` (5xx).
    For non-HTTP failures, a ``NextDNSError`` is raised with status_code=None.
    Tools that report failures as payloads should await ``api_request_payload``,
    which applies this conversion.

    ``max_response_bytes`` caps the response body at the caller's ceiling: the
    body is streamed and read no further than the cap, so an oversized answer
    never fills transport memory and is never JSON-decoded - the refusal comes
    from the wire, not from the finished document.
    """
    try:
        return await _api_request_json(
            method,
            url,
            params=params,
            json_body=json_body,
            max_response_bytes=max_response_bytes,
            content=content,
        )
    except AccessDeniedError as e:
        logger.warning("Access denied in %s %s: %s", method, redacted(url), log_safe_error(e))
        raise
    except NextDNSError:
        # Keep the typed status and response out of the generic error wrappers.
        raise
    except httpx.HTTPError as e:
        logger.error("HTTP error in %s %s: %s", method, redacted(url), log_safe_error(e))
        raise _typed_http_error(f"HTTP error in {method} {url}: {e}", *_http_error_parts(e)) from e
    except Exception as e:
        logger.error("Unexpected error in %s %s: %s", method, redacted(url), log_safe_error(e))
        raise NextDNSError(f"Unexpected error in {method} {url}: {e}", status_code=None) from e


async def _api_request_json(
    method: str,
    url: str,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    max_response_bytes: int | None = None,
    content: bytes | None = None,
) -> dict[str, Any]:
    """Send the request and return its JSON document, raising typed errors on failure.

    The response arrives through the client's streaming path under
    ``max_response_bytes`` (or the configured REST ceiling when omitted) and
    the body is read only up to the cap; crossing it raises
    :class:`NextDNSResponseTooLargeError` with nothing oversized ever buffered
    or parsed. The capped body is then re-exposed as an ordinary buffered
    :class:`httpx.Response` so the status, empty-body and error-document
    handling below is the same on both paths.
    """
    response = await _request_capped(
        method, url, params, json_body, _rest_response_ceiling(max_response_bytes), content=content
    )
    response.raise_for_status()
    if _is_empty_success(response):
        return {"success": True}
    data: dict[str, Any] = response.json()
    _reject_error_document(method, url, response, data)
    return data


def _rest_response_ceiling(max_response_bytes: int | None) -> int:
    """The explicit cap when given, otherwise the serving server's configured REST ceiling."""
    if max_response_bytes is not None:
        return max_response_bytes
    config = current_server_config()
    return get_rest_max_response_bytes() if config is None else config.rest_max_response_bytes


# Extra wire allowance for compressed bodies: the decoded cap plus gzip's slack.
_WIRE_OVERHEAD_ALLOWANCE = 1 << 12
#: Encodings the capped custom decoder supports; pinned so httpx cannot
#: negotiate ``br``/``zstd`` (which its default ``Accept-Encoding`` offers).
CAPPED_ACCEPT_ENCODING = "gzip, deflate"


def _wire_ceiling(max_bytes: int) -> int:
    """Wire-read allowance for a compressed body: the decoded cap plus encoding slack.

    A compressed body's wire bytes always exceed its decoded bytes a little
    (header, block framing, trailer). Cutting the wire read at the decoded cap
    would truncate a valid body whose decoded size fits the cap. Legitimate
    encoders add well under 0.1%; the allowance leaves room for them while
    still bounding how much a hostile low-amplification stream can make this
    reader read.
    """
    return max_bytes + max(_WIRE_OVERHEAD_ALLOWANCE, max_bytes // 4)


#: Bytes retained while deciding whether a ``deflate`` body is zlib-wrapped
#: or raw. Framing is settled by the first bytes of the stream, so a small
#: probe window is enough - and an unbounded window would let a hostile body
#: that consumes input without emitting output (a run of empty stored
#: blocks) retain and re-copy nearly the whole wire allowance.
_FRAMING_PROBE_BYTES = 1 << 15


class _DeflateDecoder:
    """Zlib-wrapped deflate decoder with httpx's raw-deflate fallback.

    Some servers send raw (headerless) deflate under ``Content-Encoding:
    deflate``. Until the framing of the body is settled, a zlib header error
    retries the accumulated head of the stream as raw deflate
    (``-zlib.MAX_WBITS``): an empty or 1-byte first chunk is buffered by the
    wrapped decoder without erroring, so the retry window only closes on
    real output, never on an empty read.

    Framing is settled by the stream's first bytes, so the decoder keeps at
    most :data:`_FRAMING_PROBE_BYTES` of them and feeds the wrapped decoder
    no more than that - an unbounded window would let a body that consumes
    input while emitting output (a run of empty stored blocks) retain and
    re-copy nearly the whole wire allowance. Whatever of the current chunk
    exceeds the window is stashed and replayed through
    :attr:`unconsumed_tail` once framing is settled, so a legitimate
    body never depends on how the wire happened to be chunked. Once the
    window is full with no error the body is wrapped, and after framing is
    settled a zlib error is a corrupt body, never a second guess.
    """

    def __init__(self) -> None:
        self._decoder: Any = zlib.decompressobj()
        self._framing_open = True
        self._probe = bytearray()
        self._stashed = bytearray()

    @property
    def eof(self) -> bool:
        return bool(self._decoder.eof) and not self._stashed

    @property
    def unconsumed_tail(self) -> bytes:
        tail: bytes = self._decoder.unconsumed_tail
        return tail + bytes(self._stashed) if self._stashed else tail

    @property
    def unused_data(self) -> bytes:
        return bytes(self._decoder.unused_data)

    def _settle_wrapped(self) -> None:
        """Commit to zlib-wrapped framing and stop retaining the head."""
        self._framing_open = False
        self._probe.clear()

    def _retry_as_raw(self, max_length: int, original: zlib.error) -> bytes:
        """Commit to raw deflate by re-reading the retained head that way."""
        raw_decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        try:
            piece = raw_decoder.decompress(bytes(self._probe), max_length)
        except zlib.error:
            raise original from None
        self._decoder = raw_decoder
        self._framing_open = False
        self._probe.clear()
        return piece

    def decompress(self, data: bytes, max_length: int) -> bytes:
        if not self._framing_open:
            # A settled call receives whatever was stashed inside ``data``,
            # so the stash must not be exposed again - that would hand the
            # same bytes to the decoder twice.
            self._stashed.clear()
            return bytes(self._decoder.decompress(data, max_length))
        room = _FRAMING_PROBE_BYTES - len(self._probe)
        head, excess = data[:room], data[room:]
        self._probe += head
        self._stashed += excess
        try:
            piece: bytes = self._decoder.decompress(head, max_length)
        except zlib.error as e:
            return self._retry_as_raw(max_length, e)
        if piece or excess:
            self._settle_wrapped()
        return piece


def _zlib_decoder_for(response: httpx.Response, *, require_identity: bool = False) -> Any:
    """Build a bounded zlib decoder for the response encoding, None for identity, or refuse the rest.

    ``require_identity`` is for callers that asked the upstream for an
    uncompressed body (the log-download paths send ``Accept-Encoding:
    identity``): any encoding header there is unexpected. Decoding it under
    the download quota as the per-call output budget is how a small
    compressed payload turns into a gigabyte-sized allocation, so it is
    refused up front.
    """
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding in ("", "identity"):
        return None
    if require_identity:
        raise httpx.DecodingError(f"Unexpected response Content-Encoding: {encoding}", request=response.request)
    if encoding in ("gzip", "x-gzip"):
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    if encoding == "deflate":
        return _DeflateDecoder()
    raise httpx.DecodingError(f"Unsupported response Content-Encoding: {encoding}", request=response.request)


async def _raw_chunks_bounded(response: httpx.Response, limit: int, over: list[bool]) -> AsyncIterator[bytes]:
    """Yield raw wire chunks, reading at most ``limit + 1`` bytes in total.

    Whether the read crossed ``limit`` is appended to ``over`` rather than
    raised here: for an identity body the limit *is* the caller's decoded
    cap, and crossing it is the caller's truncation signal, not this helper's
    error.
    """
    if response.is_stream_consumed:
        content = response.content
        over.append(len(content) > limit)
        yield content[: limit + 1]
        return
    total = 0
    async for raw in response.aiter_raw():
        remaining = limit + 1 - total
        chunk = raw[:remaining]
        total += len(chunk)
        yield chunk
        if total > limit:
            break
    over.append(total > limit)


def _require_complete_stream(decoder: Any, response: httpx.Response, wire_over: bool, wire_limit: int) -> None:
    """Fail closed when a compressed stream was cut short by its wire allowance or its upstream.

    Per-member ``unused_data`` and trailing bytes are handled in
    :class:`_CappedInflater` while streaming; by the time the wire is exhausted
    the live decoder must simply have reached ``eof``.
    """
    if wire_over:
        raise NextDNSResponseTooLargeError(
            f"Compressed response body exceeded the {wire_limit}-byte wire ceiling", wire_limit
        )
    if not decoder.eof:
        raise httpx.DecodingError("Response ended before the compressed stream was complete", request=response.request)


class _CappedInflater:
    """Decompress raw chunks under a shared decoded-byte budget.

    Tracks the live decoder, parked bytes (``unconsumed_tail`` or a follow-on
    gzip member's bytes after ``eof``), and cumulative output count across
    concatenated RFC 1952 gzip members.
    """

    def __init__(
        self,
        decoder: Any,
        max_bytes: int,
        response: httpx.Response,
        *,
        gzip_members: bool = False,
    ) -> None:
        self._decoder: Any = decoder
        self._max_bytes = max_bytes
        self._response = response
        self._gzip_members = gzip_members
        self._pending = b""
        self._total = 0

    def _advance_member(self) -> None:
        """Start a fresh gzip member after ``eof``, or reject trailing deflate bytes."""
        if not self._decoder.eof:
            return
        if not self._gzip_members:
            raise httpx.DecodingError(
                "Compressed response ended with unexpected trailing data", request=self._response.request
            )
        self._decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)

    def _decompress_pending(self) -> bytes:
        """Inflate parked bytes under the remaining output budget."""
        try:
            piece: bytes = self._decoder.decompress(self._pending, self._max_bytes + 1 - self._total)
        except zlib.error as e:
            raise httpx.DecodingError("Failed to decompress response body", request=self._response.request) from e
        self._total += len(piece)
        self._pending = self._decoder.unconsumed_tail or self._decoder.unused_data
        return piece

    def _drain(self) -> Iterator[bytes]:
        """Yield inflated chunks while bytes remain parked under the output budget."""
        while self._pending and self._total <= self._max_bytes:
            self._advance_member()
            piece = self._decompress_pending()
            if piece:
                yield piece

    async def inflate(
        self,
        raw_chunks: AsyncIterator[bytes],
        wire_over: list[bool],
        wire_limit: int,
    ) -> AsyncIterator[bytes]:
        """Yield at most ``max_bytes + 1`` decoded bytes and fail closed on truncation."""
        async for raw in raw_chunks:
            self._pending += raw
            for piece in self._drain():
                yield piece
            if self._total > self._max_bytes:
                return
        _require_complete_stream(self._decoder, self._response, bool(wire_over and wire_over[-1]), wire_limit)


def _capped_request_headers(headers: dict[str, str] | None) -> dict[str, str]:
    """Caller headers with the capped decoder's encodings pinned.

    httpx's default ``Accept-Encoding`` also offers ``br``/``zstd``; the
    bounded zlib decoder refuses those, so negotiation is pinned to what it
    can decode before the request is made.
    """
    pinned = {k: v for k, v in (headers or {}).items() if k.lower() != "accept-encoding"}
    pinned["Accept-Encoding"] = CAPPED_ACCEPT_ENCODING
    return pinned


def _decoder_for_response(response: httpx.Response, *, require_identity: bool = False) -> Any:
    """The decoder for ``response``, or None when its bytes are already decoded.

    An already-consumed httpx response carries decoded ``.content`` bytes,
    so re-inflating them against ``content-encoding`` would fail; the
    ``require_identity`` refusal is still enforced first so a consumed
    compressed response cannot slip past a caller that demanded identity.
    """
    if response.is_stream_consumed:
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if require_identity and encoding not in ("", "identity"):
            raise httpx.DecodingError(f"Unexpected response Content-Encoding: {encoding}", request=response.request)
        return None
    return _zlib_decoder_for(response, require_identity=require_identity)


async def iter_decoded_body_capped(
    response: httpx.Response, max_bytes: int, *, require_identity: bool = False
) -> AsyncIterator[bytes]:
    """Yield decoded body chunks totaling at most ``max_bytes + 1`` bytes.

    httpx's ``aiter_bytes`` decompresses each wire chunk without an output
    bound, so a few KiB of gzip can expand into megabytes in memory before a
    caller's cap check ever runs. Reading ``aiter_raw`` under a wire allowance
    (the decoded cap for identity bodies, a slack-adjusted cap for compressed
    ones) and inflating through ``zlib.decompressobj`` with a per-call output
    budget keeps both the wire read and the decoded output bounded. At most
    one byte past ``max_bytes`` is yielded, which is enough for a caller to
    detect truncation. A compressed body that finishes under the budget must
    have reached the end of its stream; a truncated one raises
    ``httpx.DecodingError``. ``require_identity`` refuses any encoding header
    other than ``identity`` instead of decoding it.
    """
    # A stream consumed via `aiter_raw()` raises `ResponseNotRead` on
    # `.content`, as httpx itself does.
    decoder = _decoder_for_response(response, require_identity=require_identity)
    if decoder is None:
        async for chunk in _raw_chunks_bounded(response, max_bytes, []):
            yield chunk
        return
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    wire_limit = _wire_ceiling(max_bytes)
    wire_over: list[bool] = []
    raw_chunks = _raw_chunks_bounded(response, wire_limit, wire_over)
    inflater = _CappedInflater(decoder, max_bytes, response, gzip_members=encoding in ("gzip", "x-gzip"))
    async for chunk in inflater.inflate(raw_chunks, wire_over, wire_limit):
        yield chunk


async def read_body_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """Read a (possibly streaming) response's decoded body, bounded to ``max_bytes + 1`` bytes.

    Decompression and chunk slicing share :func:`iter_decoded_body_capped`,
    so a small gzip payload cannot expand past the caller's budget and an
    oversized chunk is never appended whole. The extra byte preserves the
    caller's truncation signal (``len(body) > max_bytes``).
    """
    return b"".join([chunk async for chunk in iter_decoded_body_capped(response, max_bytes)])


def buffered_response(status_code: int, headers: httpx.Headers, body: bytes, request: httpx.Request) -> httpx.Response:
    """Rebuild a buffered response around decoded body bytes, stripping stale headers.

    The body bytes are already decoded, so the copied headers must not keep
    ``content-encoding`` (or the now-wrong ``content-length``): an
    :class:`httpx.Response` built with ``content=`` runs its decoder at
    construction, and leaving the header would decompress the plain body a
    second time and die with a zlib "incorrect header check" (real-world:
    the NextDNS edge gzips larger ``;series`` answers).
    """
    stripped = httpx.Headers(headers)
    stripped.pop("content-encoding", None)
    stripped.pop("content-length", None)
    return httpx.Response(status_code, headers=stripped, content=body, request=request)


async def stream_response_capped(
    http_client: Any,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    content: bytes | None = None,
    max_response_bytes: int,
) -> httpx.Response:
    """Stream a request through ``http_client.stream`` under an incremental decoded-byte ceiling.

    The cap counts *decoded* body bytes - the bytes that would be parsed and
    returned - decompressed under a bounded output budget as they arrive. A
    body of exactly ``max_response_bytes`` passes, and a longer one is refused
    with :class:`NextDNSResponseTooLargeError` as soon as the crossing byte is
    produced. The result is a buffered copy with stale encoding headers
    stripped, so status and JSON handling read plain decoded bytes.
    """
    request_headers = _capped_request_headers(headers)
    body_kwargs: dict[str, Any]
    if content is not None:
        if not any(k.lower() == "content-type" for k in request_headers):
            request_headers["Content-Type"] = "application/json"
        body_kwargs = {"content": content}
    else:
        body_kwargs = {"json": json_body}
    async with http_client.stream(method, url, params=params, headers=request_headers, **body_kwargs) as streamed:
        body = bytearray()
        async for chunk in iter_decoded_body_capped(streamed, max_response_bytes):
            if len(body) + len(chunk) > max_response_bytes:
                logger.warning(
                    "HTTP response to %s %s exceeded the %d-byte response ceiling",
                    method,
                    redacted(url),
                    max_response_bytes,
                )
                raise NextDNSResponseTooLargeError(
                    f"HTTP response to {method} {url} exceeded the {max_response_bytes}-byte response ceiling",
                    max_response_bytes=max_response_bytes,
                )
            body += chunk
        return buffered_response(streamed.status_code, streamed.headers, bytes(body), streamed.request)


type _SingleflightKey = tuple[int, str, str, tuple[tuple[str, str], ...], int]
_IN_FLIGHT_GETS: dict[_SingleflightKey, asyncio.Task[httpx.Response]] = {}


def _singleflight_key(
    client: Any, method: str, url: str, params: dict[str, Any] | None, max_response_bytes: int
) -> _SingleflightKey:
    query = tuple(sorted(httpx.QueryParams(params).multi_items())) if params is not None else ()
    return (id(client), method.upper(), url, query, max_response_bytes)


def _consume_task_outcome(task: asyncio.Task[httpx.Response]) -> None:
    with suppress(Exception, asyncio.CancelledError):
        task.result()


async def _singleflight_get(
    client: Any, method: str, url: str, params: dict[str, Any] | None, max_response_bytes: int
) -> httpx.Response:
    """Coalesce concurrent identical GETs into one shared in-flight task with no post-completion cache."""
    key = _singleflight_key(client, method, url, params, max_response_bytes)
    task = _IN_FLIGHT_GETS.get(key)
    if task is None:

        async def _run() -> httpx.Response:
            try:
                return await stream_response_capped(
                    client, method, url, params=params, max_response_bytes=max_response_bytes
                )
            finally:
                _IN_FLIGHT_GETS.pop(key, None)

        task = asyncio.create_task(_run())
        task.add_done_callback(_consume_task_outcome)
        _IN_FLIGHT_GETS[key] = task
    return await asyncio.shield(task)


async def _request_capped(
    method: str,
    url: str,
    params: dict[str, Any] | None,
    json_body: Any,
    max_response_bytes: int,
    *,
    content: bytes | None = None,
) -> httpx.Response:
    """Body-less GETs coalesce through the single-flight map so concurrent
    identical reads share one wire request; every other shape streams directly."""
    client = await clients.get_api_client_async()
    if method.upper() == "GET" and json_body is None and content is None:
        return await _singleflight_get(client, method, url, params, max_response_bytes)
    return await stream_response_capped(
        client,
        method,
        url,
        params=params,
        json_body=json_body,
        content=content,
        max_response_bytes=max_response_bytes,
    )


def _http_error_parts(error: Exception) -> tuple[int | None, Any]:
    """The ``(status_code, response_body)`` carried by an httpx error, if any."""
    return _response_error_parts(getattr(error, "response", None))


def _is_empty_success(response: httpx.Response) -> bool:
    """A 204, or a 2xx with no body, is a successful write with nothing to return."""
    return response.status_code == 204 or not response.content


def _reject_error_document(method: str, url: str, response: httpx.Response, data: Any) -> None:
    """Raise when a 2xx answer is actually an error document; return when it is data.

    Observed: POST /allowlist on an existing entry returns 200
    ``{"errors":[{"code":"duplicate"}]}``, while the same condition on
    /privacy/blocklists returns 400. Returning that body as if it were data
    makes an error look like a success; it is normalized into the same typed
    failure every other upstream error produces. The code is named by
    ``http_error_payload`` from the body, so this message only has to say that
    the status lied.
    """
    if not (has_upstream_error(data) and "data" not in data):
        return
    raise NextDNSError(
        f"HTTP error in {method} {url}: upstream answered {response.status_code} "
        "with an error document instead of a payload",
        status_code=response.status_code,
        response_body=response.text,
        response=response,
        parsed_body=data,
    )


def _response_error_parts(response: Any) -> tuple[Any, Any]:
    """The (status code, body text) an httpx exception carried, or (None, None).

    A transport failure (connection refused, timeout) has no response at all;
    the typed exception still wants the two attributes, as None. The body read
    is the safe one: a failure caught on a *streaming* response has no
    buffered body, and reading ``.text`` there raises - the error path must
    not raise while describing a failure.
    """
    if response is None:
        return None, None
    return getattr(response, "status_code", None), response_body_text(response)


def _typed_http_error(message: str, status_code: int | None, response_body: str | None) -> NextDNSError:
    if status_code in (401, 403):
        return NextDNSAuthError(message, status_code=status_code, response_body=response_body)
    if status_code == 429:
        return NextDNSRateLimitError(message, status_code=status_code, response_body=response_body)
    if status_code is not None and 500 <= status_code < 600:
        return NextDNSServerError(message, status_code=status_code, response_body=response_body)
    return NextDNSError(message, status_code=status_code, response_body=response_body)


async def api_request_payload(
    method: str,
    url: str,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    max_response_bytes: int | None = None,
    content: bytes | None = None,
) -> dict[str, Any]:
    """Perform an API request, reporting every raised failure as an error payload.

    Awaits ``_api_request`` and translates both of its failure surfaces: an
    ``AccessDeniedError`` through ``access_denied_payload_for``, and the typed
    ``NextDNSError`` hierarchy through ``_handle_api_error``. Every tool
    therefore reports the same standardized failure shape. A response that
    crosses ``max_response_bytes`` - refused while streaming, before parsing -
    comes back as the typed ``response_too_large`` payload.
    """
    try:
        return await _api_request(
            method,
            url,
            params=params,
            json_body=json_body,
            max_response_bytes=max_response_bytes,
            content=content,
        )
    except AccessDeniedError as e:
        return access_denied_payload_for(e)
    except NextDNSResponseTooLargeError as e:
        return error_payload(ErrorCode.RESPONSE_TOO_LARGE, str(e), max_response_bytes=e.max_response_bytes)
    except NextDNSError as e:
        return _note_404_on_a_profile_path(_handle_api_error(e), url)


setattr(api_request_payload, RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE, True)


def is_error_payload(payload: Any) -> bool:
    """Say whether a payload from ``api_request_payload`` is a typed failure.

    The whole classification behind the ``(payload, error)`` convention the
    analytics tools use (AGENT.md): a typed failure carries a
    ``code`` and an ``error`` and never a ``data`` key; a 2xx body that merely
    happens to carry an ``error`` key is data. It lives here, next to the
    wrapper that produces those payloads, so the analytics fetchers cannot each
    keep their own copy of the contract and drift apart on it.
    """
    return has_error_field(payload) and "code" in payload and "data" not in payload


async def fetch_analytics_payload(
    url: str,
    params: dict[str, Any] | None = None,
    *,
    max_response_bytes: int | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch an analytics payload and split success from typed failure.

    Awaits ``api_request_payload`` and classifies the result with
    ``is_error_payload``, returning ``(payload, None)`` on success and
    ``(None, error_payload)`` on a typed failure - the one place that shape is
    built. ``max_response_bytes`` is passed through unchanged, because the cap
    is the caller's decision: ``;series`` endpoints run under
    ``MAX_SERIES_RESPONSE_BYTES`` at every door, and the dashboard's bounded
    analytics endpoints under its own ``MAX_DASHBOARD_RESPONSE_BYTES``
    (``apps/dashboard/data.py``). A caller that names no cap
    gets the configured REST ceiling (``NEXTDNS_REST_MAX_RESPONSE_BYTES``).
    """
    payload = await api_request_payload("GET", url, params=params, max_response_bytes=max_response_bytes)
    if is_error_payload(payload):
        return None, payload
    return payload, None


_PROFILE_PATH_RE = re.compile(r"^/profiles/([^/?#]+)")


def _note_404_on_a_profile_path(payload: dict[str, Any], url: str) -> dict[str, Any]:
    """Say which id a 404 under ``/profiles/<id>`` could be blaming.

    A 404 on that path has two possible causes and the upstream answer does not
    say which: the profile id is wrong, or the entry within the profile is.
    Live runs show the first happening because the tool description shows a
    ``profile_id="abc123"`` example and the caller sends exactly that - a
    six-character hex string, which is the shape of a real NextDNS profile id,
    so nothing about it reads as a placeholder.

    The hint names both possibilities rather than guessing one, and where to get a
    real profile id: ``listProfiles()``, the tool that lists them.
    """
    if not isinstance(payload, dict) or payload.get("upstream_code") != "notFound":
        return payload
    if not _PROFILE_PATH_RE.match(url):
        return payload
    return {
        **payload,
        "hint": (
            "a 404 here means the profile id or the entry id in this request does not exist. "
            "listProfiles() returns the profile ids this API key can access"
        ),
    }
