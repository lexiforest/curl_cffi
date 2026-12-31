from contextlib import suppress
import re
import warnings
import weakref
from functools import cached_property
from io import BufferedReader, BytesIO
from json import loads as _stdlib_loads
from typing import Any, Optional, Union
from collections.abc import Callable
from datetime import timedelta

from ..curl import Curl
from ..utils import CurlCffiWarning
from .cookies import Cookies
from .exceptions import HTTPError, StreamConsumedError
from .headers import Headers
from .streams import (
    _AsyncRawReader,
    _AsyncStreamBody,
    _RawReader,
    _StreamBody,
)

# Use orjson if present. orjson.loads() is faster but accepts no keyword
# arguments, so Response.json() falls back to stdlib json when kwargs are given.
try:
    from orjson import loads
except ImportError:
    loads = _stdlib_loads

with suppress(ImportError):
    from markdownify import markdownify as md
    import readability as rd

CHARSET_RE = re.compile(r"""charset\s*=\s*["']?([\w-]+)["']?""", re.IGNORECASE)
# https://www.rfc-editor.org/rfc/rfc7159#section-8.1
JSON_NATIVE_ENCODINGS = {
    "utf-8",
    "utf8",
    "utf-8-sig",
    "utf-16",
    "utf16",
    "utf-16-be",
    "utf-16-le",
    "utf-16be",
    "utf-16le",
    "utf-32",
    "utf32",
    "utf-32-be",
    "utf-32-le",
    "utf-32be",
    "utf-32le",
}
REDIRECT_STATI = (301, 302, 303, 307, 308)


class _LineSplitter:
    """Split chunks into the same lines as splitting the whole body at once."""

    def __init__(self, delimiter: Optional[bytes] = None):
        self._delimiter = delimiter or None
        # Pieces of the unfinished line, joined once when the line ends.
        self._pending: list[bytes] = []
        # End of the last chunk that may start a delimiter split between chunks.
        self._carry = b""
        # The last chunk ended with "\r", which may be half of "\r\n".
        self._skip_lf = False

    def feed(self, chunk: bytes) -> list[bytes]:
        if not chunk:
            return []
        if self._delimiter is None:
            if self._skip_lf and chunk[:1] == b"\n":
                chunk = chunk[1:]
            self._skip_lf = chunk[-1:] == b"\r"
            lines = chunk.splitlines()
            if not chunk or chunk[-1:] in (b"\n", b"\r"):
                lines.append(b"")
        else:
            lines = (self._carry + chunk).split(self._delimiter)
            last = lines[-1]
            cut = max(len(last) - len(self._delimiter) + 1, 0)
            lines[-1], self._carry = last[:cut], last[cut:]
        self._pending.append(lines[0])
        if len(lines) == 1:
            return []
        lines[0] = b"".join(self._pending)
        self._pending = [lines.pop()]
        return lines

    def flush(self) -> list[bytes]:
        line = b"".join(self._pending) + self._carry
        if line or (self._delimiter and self._pending):
            return [line]
        return []


class Request:
    """Representing a sent request.

    Attributes:
        url: request url.
        headers: request headers.
        method: request http method.
        body: request body as bytes, or None if not provided.
    """

    def __init__(
        self,
        url: str,
        headers: Headers,
        method: str,
        body: Optional[bytes] = None,
    ):
        self.url = url
        self.headers = headers
        self.method = method
        self.body = body


class Response:
    """Contains information the server sends.

    Attributes:
        url: url used in the request.
        auto_decompress: whether automatic response decompression was enabled.
        content: decoded response body in bytes, empty in raw mode.
        text: response body as a string, empty in raw mode.
        status_code: http status code.
        reason: http response reason, such as OK, Not Found.
        ok: is status_code in [200, 400)?
        headers: response headers.
        cookies: response cookies.
        elapsed: timedelta of the request duration.
        encoding: http body encoding.
        charset: alias for encoding.
        primary_ip: primary ip of the server.
        primary_port: primary port of the server.
        local_ip: local ip used in this connection.
        local_port: local port used in this connection.
        charset_encoding: encoding specified by the Content-Type header.
        default_encoding: encoding for decoding response content if charset is not found
            in headers. Defaults to "utf-8". Can be set to a callable for automatic
            detection.
        redirect_count: how many redirects happened.
        redirect_url: the final redirected url.
        http_version: http version used.
        history: redirect responses, in request order. Response bodies are not
            available.
        download_size: total downloaded bytes (body).
        upload_size: total uploaded bytes (body).
        header_size: total header size.
        request_size: request size.
        response_size: download_size + header_size
    """

    auto_decompress: bool = True

    def __init__(self, curl: Optional[Curl] = None, request: Optional[Request] = None):
        self.curl = curl
        self.request = request
        self.url = ""
        self.content = b""
        self._raw_body = b""
        self._stream_consumed = False
        self.status_code = 200
        self.reason = "OK"
        self.ok = True
        self.headers = Headers()
        self.cookies = Cookies()
        self.elapsed: timedelta = timedelta()
        self.default_encoding: Union[str, Callable[[bytes], str]] = "utf-8"
        self.redirect_count = 0
        self.redirect_url = ""
        self.http_version = 0
        self.primary_ip: str = ""
        self.primary_port: int = 0
        self.local_ip: str = ""
        self.local_port: int = 0
        self.history: list[Response] = []
        self.infos: dict[str, Any] = {}
        self._stream: Optional[Union[_StreamBody, _AsyncStreamBody]] = None
        self._stream_closed = False
        self.download_size: int = 0
        self.upload_size: int = 0
        self.header_size: int = 0
        self.request_size: int = 0
        self.response_size: int = 0

    def __getstate__(self) -> dict[str, Any]:
        if self._stream is not None:
            raise TypeError(
                "Streaming responses cannot be pickled; make the request without "
                "stream=True before pickling the response."
            )

        state = self.__dict__.copy()
        state.pop("curl", None)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state)
        self.curl = None
        self._stream_closed = True

    def _set_stream(self, stream: Union[_StreamBody, _AsyncStreamBody]) -> None:
        self._stream = stream
        # A stream that's dropped without being read or closed is aborted, so its
        # handle and connection are released.
        weakref.finalize(self, stream.close).atexit = False

    def _check_decoded_stream(self) -> None:
        if not self.auto_decompress:
            raise ValueError(
                "Decoded content is unavailable with auto_decompress=False. "
                "Use raw.read(), iter_raw(), or aiter_raw()."
            )

    @cached_property
    def raw(self):
        """Read encoded bytes. Await read() for an asynchronous stream."""
        if self.auto_decompress:
            raise ValueError("Raw access requires auto_decompress=False")
        if self._stream is None:
            return BytesIO(self._raw_body)
        if isinstance(self._stream, _AsyncStreamBody):
            return _AsyncRawReader(self.aiter_raw(), self.aclose)
        return BufferedReader(_RawReader(self.iter_raw(), self.close))

    def _claim_raw_stream(self):
        if self.auto_decompress:
            raise ValueError("Raw access requires auto_decompress=False")
        if self._stream_consumed or self._stream_closed:
            raise StreamConsumedError("Response stream is closed or already consumed")
        self._stream_consumed = True

    def iter_raw(self, chunk_size: int | None = None):
        """Yield encoded body bytes, without HTTP transfer framing."""
        if chunk_size:
            warnings.warn(
                "chunk_size is ignored, there is no way to tell curl that.",
                CurlCffiWarning,
                stacklevel=2,
            )
        if self._stream is None:
            if self.auto_decompress:
                raise ValueError("Raw access requires auto_decompress=False")
            if self._raw_body:
                yield self._raw_body
        else:
            if not isinstance(self._stream, _StreamBody):
                raise RuntimeError("Use aiter_raw() with an async stream")
            self._claim_raw_stream()
            yield from self._iter_stream()

    async def aiter_raw(self, chunk_size: int | None = None):
        """Asynchronously yield encoded body bytes without transfer framing."""
        if chunk_size:
            warnings.warn(
                "chunk_size is ignored, there is no way to tell curl that.",
                CurlCffiWarning,
                stacklevel=2,
            )
        if self._stream is None:
            for chunk in self.iter_raw():
                yield chunk
            return
        if not isinstance(self._stream, _AsyncStreamBody):
            raise RuntimeError("Use iter_raw() with a sync stream")
        self._claim_raw_stream()
        async for chunk in self._aiter_stream():
            yield chunk

    @property
    def charset(self) -> str:
        """Alias for encoding."""
        return self.encoding

    @property
    def encoding(self) -> str:
        """
        Determines the encoding to decode byte content into text.

        The method follows a specific priority to decide the encoding:
        1. If ``.encoding`` has been explicitly set, it is used.
        2. The encoding specified by the ``charset`` parameter in the ``Content-Type``
            header.
        3. The encoding specified by the ``default_encoding`` attribute. This can either
            be a string (e.g., "utf-8") or a callable for charset autodetection.
        """
        if not hasattr(self, "_encoding"):
            encoding = self.charset_encoding
            if encoding is None:
                if isinstance(self.default_encoding, str):
                    encoding = self.default_encoding
                elif callable(self.default_encoding):
                    encoding = self.default_encoding(self.content)
            self._encoding = encoding or "utf-8"
        return self._encoding

    @encoding.setter
    def encoding(self, value: str) -> None:
        if hasattr(self, "_text"):
            raise ValueError("Cannot set encoding after text has been accessed")
        self._encoding = value

    @property
    def charset_encoding(self) -> Optional[str]:
        """Return the encoding, as specified by the Content-Type header."""
        content_type = self.headers.get("Content-Type")
        if content_type:
            charset_match = CHARSET_RE.search(content_type)
            return charset_match.group(1) if charset_match else None
        return None

    @property
    def text(self) -> str:
        if not hasattr(self, "_text"):
            if not self.content:
                self._text = ""
            else:
                self._text = self._decode(self.content)
        return self._text

    def markdown(self) -> str:
        doc = rd.Document(self.content)
        title = doc.title()
        summary = doc.summary(html_partial=True)
        body_as_md = md(f"<h1>{title}</h1><main>{summary}</main>")
        return body_as_md

    def _decode(self, content: bytes) -> str:
        try:
            return content.decode(self.encoding, errors="replace")
        except (UnicodeDecodeError, LookupError):
            return content.decode("utf-8-sig")

    def raise_for_status(self):
        """Raise an error if status code is not in [200, 400)"""
        if not self.ok:
            raise HTTPError(f"HTTP Error {self.status_code}: {self.reason}", 0, self)

    @property
    def is_redirect(self) -> bool:
        """Whether this response is a well-formed redirect."""
        return "location" in self.headers and self.status_code in REDIRECT_STATI

    def iter_lines(self, chunk_size=None, decode_unicode=False, delimiter=None):
        """
        iterate streaming content line by line.

        Lines are split on ``\\n``, ``\\r`` and ``\\r\\n``, or on ``delimiter``
        when given, the same way however the body is chunked.
        """
        splitter = _LineSplitter(delimiter)
        for chunk in self.iter_content(
            chunk_size=chunk_size, decode_unicode=decode_unicode
        ):
            yield from splitter.feed(chunk)
        yield from splitter.flush()

    def iter_content(self, chunk_size=None, decode_unicode=False):
        """
        iterate streaming content chunk by chunk in bytes.

        The body is read from the network as it's iterated. If you stop early,
        close the response to release the connection.
        """
        self._check_decoded_stream()
        if chunk_size:
            warnings.warn(
                "chunk_size is ignored, there is no way to tell curl that.",
                CurlCffiWarning,
                stacklevel=2,
            )
        if decode_unicode:
            raise NotImplementedError()

        yield from self._iter_stream()

    def _iter_stream(self):
        stream = self._stream
        assert isinstance(stream, _StreamBody), "stream mode is not enabled."
        while True:
            try:
                chunk = stream.read()
            except BaseException:
                self.close()
                raise
            if chunk is None:
                break
            yield chunk
        self.close()

    def json(
        self, *, path: Optional[str] = None, default: Any = None, **kw: Any
    ) -> Any:
        """Parse JSON, optionally returning the first JSONPath match.

        Path selection requires ``curl_cffi[extra]``. Return ``default`` (None
        if omitted) only when no matches exist; decoding and path errors raise.
        Additional keyword arguments are passed to the JSON decoder.
        """
        _loads = _stdlib_loads if kw else loads
        charset_encoding = self.charset_encoding
        content = self.content
        if charset_encoding is not None:
            encoding = charset_encoding.lower().replace("_", "-")
            if encoding not in JSON_NATIVE_ENCODINGS:
                content = self.text
        data = _loads(content, **kw)
        if path is None:
            return data
        if not isinstance(path, str):
            raise TypeError("path must be a string")
        if not path.strip():
            raise ValueError("path must not be empty")
        try:
            from jsonpath_ng.exceptions import JSONPathError
            from jsonpath_ng.ext import parse
        except ImportError as exc:
            raise ImportError(
                'JSONPath selection requires installing "curl_cffi[extra]"'
            ) from exc
        expression = path.strip()
        if expression.startswith("."):
            expression = "$" + expression
        try:
            matches = parse(expression).find(data)
        except JSONPathError as exc:
            raise ValueError(f"Invalid JSONPath: {path!r}") from exc
        return matches[0].value if matches else default

    def close(self):
        """Close the streaming connection, only valid in stream mode.

        Aborts the transfer if the body has not been fully read.
        """
        if self._stream is None or self._stream_closed:
            return
        self._stream_closed = True
        self._stream.close()

    async def aiter_lines(self, chunk_size=None, decode_unicode=False, delimiter=None):
        """
        iterate streaming content line by line.

        Lines are split on ``\\n``, ``\\r`` and ``\\r\\n``, or on ``delimiter``
        when given, the same way however the body is chunked.
        """
        splitter = _LineSplitter(delimiter)
        async for chunk in self.aiter_content(
            chunk_size=chunk_size, decode_unicode=decode_unicode
        ):
            for line in splitter.feed(chunk):
                yield line
        for line in splitter.flush():
            yield line

    async def aiter_content(self, chunk_size=None, decode_unicode=False):
        """
        iterate streaming content chunk by chunk in bytes.

        The body is read from the network as it's iterated. If you stop early,
        close the response to release the connection.
        """
        self._check_decoded_stream()
        if chunk_size:
            warnings.warn(
                "chunk_size is ignored, there is no way to tell curl that.",
                CurlCffiWarning,
                stacklevel=2,
            )
        if decode_unicode:
            raise NotImplementedError()

        async for chunk in self._aiter_stream():
            yield chunk

    async def _aiter_stream(self):
        stream = self._stream
        assert isinstance(stream, _AsyncStreamBody), "stream mode is not enabled."
        while True:
            try:
                chunk = await stream.read()
            except BaseException:
                await self.aclose()
                raise
            if chunk is None:
                await self.aclose()
                return
            yield chunk

    async def atext(self) -> str:
        """
        Return a decoded string.
        """
        return self._decode(await self.acontent())

    async def acontent(self) -> bytes:
        """wait and read the streaming content in one bytes object."""
        chunks = []
        async for chunk in self.aiter_content():
            chunks.append(chunk)
        return b"".join(chunks)

    async def aclose(self):
        """Close the streaming connection, only valid in stream mode.

        Aborts the transfer if the body has not been fully read.
        """
        stream = self._stream
        if stream is None:
            return
        self._stream_closed = True
        if isinstance(stream, _AsyncStreamBody):
            await stream.aclose()
        else:
            stream.close()

    # It prints the status code of the response instead of the object's memory location.
    def __repr__(self) -> str:
        return f"<Response [{self.status_code}]>"
