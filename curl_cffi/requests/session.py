from __future__ import annotations

import asyncio
import http.cookies
import os
import random
import sys
import threading
import time
import warnings
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    Awaitable,
    Callable,
    Generator,
)
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from io import BytesIO
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    Optional,
    TypedDict,
    TypeVar,
    Union,
    cast,
)
from urllib.parse import urljoin, urlparse
from weakref import WeakSet

from ..aio import AsyncCurl
from ..const import CurlFollow, CurlHttpVersion, CurlInfo, CurlOpt
from ..curl import Curl, CurlError, CurlMime, CurlShare
from ..utils import CurlCffiWarning
from .cache import CacheBackend, CacheSpec, normalize_cache_backend
from .cookies import Cookies, CookieTypes
from .exceptions import (
    RequestException,
    SessionClosed,
    code2error,
)
from .headers import Headers, HeaderTypes
from .impersonate import BrowserTypeLiteral, ExtraFingerprints, ExtraFpDict
from .models import Request, Response
from .streams import (
    DEFAULT_STREAM_BUFFER_CHUNKS,
    RequestContent,
    RequestData,
    SyncRequestContent,
    _AsyncIterableReader,
    _AsyncStreamBody,
    _capture_body_position,
    _rewind_body,
    _StreamBody,
)
from .utils import (
    NOT_SET,
    HttpVersionLiteral,
    NotSetType,
    encode_request_body,
    quote_path_and_params,
    request_body_content_type,
    requote_uri,
    set_curl_options,
    update_url_params,
)
from .websockets import (
    AsyncWebSocket,
    AsyncWebSocketContext,
    WebSocket,
    WebSocketRetryStrategy,
    WsCloseCode,
)

# Added in 3.13: https://docs.python.org/3/library/typing.html#typing.TypeVar.__default__
if sys.version_info >= (3, 13):
    R = TypeVar("R", bound=Response, default=Response)
else:
    R = TypeVar("R", bound=Response)

T = TypeVar("T")

if TYPE_CHECKING:
    if sys.version_info >= (3, 11):
        from typing import Unpack
    else:
        from typing_extensions import Unpack

    from ..curl import CurlWsFrame
    from ..fingerprints import Fingerprint

    class ProxySpec(TypedDict, total=False):
        all: str
        http: str
        https: str
        ws: str
        wss: str

    class BaseSessionParams(Generic[R], TypedDict, total=False):
        headers: Optional[HeaderTypes]
        cookies: Optional[CookieTypes]
        auth: Optional[tuple[str, str]]
        proxies: Optional[ProxySpec]
        proxy: Optional[str]
        proxy_auth: Optional[tuple[str, str]]
        base_url: Optional[str]
        params: Optional[dict]
        verify: bool
        proxy_verify: Optional[Union[bool, str]]
        timeout: Union[float, tuple[float, float]]
        trust_env: bool
        allow_redirects: Union[bool, CurlFollow, str]
        max_redirects: int
        retry: Union[int, RetryStrategy]
        impersonate: Optional[Union[BrowserTypeLiteral, str, Fingerprint]]
        ja3: Optional[str]
        akamai: Optional[str]
        perk: Optional[str]
        extra_fp: Optional[Union[ExtraFingerprints, ExtraFpDict]]
        default_headers: bool
        default_encoding: Union[str, Callable[[bytes], str]]
        curl_options: Optional[dict]
        curl_infos: Optional[list]
        http_version: Optional[Union[CurlHttpVersion, HttpVersionLiteral]]
        debug: bool
        interface: Optional[str]
        dns: Optional[Union[str, list[str]]]
        doh_url: Optional[str]
        cert: Optional[Union[str, tuple[str, str]]]
        response_class: Optional[type[R]]
        discard_cookies: bool
        raise_for_status: bool
        cache: Optional[CacheSpec]

    class _TransferParams(TypedDict, total=False):
        cookies: Optional[CookieTypes]
        auth: Optional[tuple[str, str]]
        timeout: Optional[Union[float, tuple[float, float], object]]
        allow_redirects: Optional[Union[bool, CurlFollow, str]]
        max_redirects: Optional[int]
        proxies: Optional[ProxySpec]
        proxy: Optional[str]
        proxy_auth: Optional[tuple[str, str]]
        verify: Optional[bool]
        proxy_verify: Optional[Union[bool, str]]
        referer: Optional[str]
        accept_encoding: Optional[str]
        content_callback: Optional[Callable]
        impersonate: Optional[Union[BrowserTypeLiteral, str, Fingerprint]]
        ja3: Optional[str]
        akamai: Optional[str]
        perk: Optional[str]
        extra_fp: Optional[Union[ExtraFingerprints, ExtraFpDict]]
        default_headers: Optional[bool]
        default_encoding: Union[str, Callable[[bytes], str]]
        http_version: Optional[Union[CurlHttpVersion, HttpVersionLiteral]]
        interface: Optional[str]
        dns: Optional[Union[str, list[str]]]
        doh_url: Optional[str]
        cert: Optional[Union[str, tuple[str, str]]]
        max_recv_speed: int
        stream_buffer_chunks: int
        discard_cookies: bool

    class StreamRequestParams(_TransferParams, total=False):
        params: Optional[Union[dict, list, tuple]]
        data: Optional[RequestData]
        content: Optional[RequestContent]
        json: Optional[dict | list]
        headers: Optional[HeaderTypes]
        files: Optional[dict]
        multipart: Optional[CurlMime]
        quote: Union[str, Literal[False]]

    class RequestParams(StreamRequestParams, total=False):
        stream: Optional[bool]

    class SendParams(_TransferParams, total=False):
        stream: Optional[bool]

else:

    class _Unpack:
        @staticmethod
        def __getitem__(*args: Any, **kwargs: Any):
            pass

    Unpack = _Unpack()

    ProxySpec = dict[str, str]
    BaseSessionParams = TypedDict
    StreamRequestParams, RequestParams, SendParams = TypedDict, TypedDict, TypedDict

ThreadType = Literal["eventlet", "gevent"]
HttpMethod = Literal[
    "GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD", "TRACE", "PATCH", "QUERY"
]


def _check_stream_buffer_chunks(
    stream: Optional[bool], stream_buffer_chunks: Any
) -> None:
    if stream and (
        isinstance(stream_buffer_chunks, bool)
        or not isinstance(stream_buffer_chunks, int)
        or stream_buffer_chunks < 1
    ):
        raise ValueError("stream_buffer_chunks must be a positive integer")


def _is_absolute_url(url: str) -> bool:
    """Check if the provided url is an absolute url"""
    parsed_url = urlparse(url)
    return bool(parsed_url.scheme and parsed_url.hostname)


RetryBackoff = Literal["linear", "exponential"]


@dataclass
class RetryStrategy:
    count: int
    delay: float = 0.0
    jitter: float = 0.0
    backoff: RetryBackoff = "linear"


def _normalize_retry(retry: Optional[Union[int, RetryStrategy]]) -> RetryStrategy:
    if retry is None:
        retry = 0
    if isinstance(retry, RetryStrategy):
        strategy = retry
    elif isinstance(retry, int):
        strategy = RetryStrategy(count=retry)
    else:
        raise TypeError("retry must be an int or RetryStrategy")
    if strategy.count < 0:
        raise ValueError("retry.count must be >= 0")
    if strategy.delay < 0:
        raise ValueError("retry.delay must be >= 0")
    if strategy.jitter < 0:
        raise ValueError("retry.jitter must be >= 0")
    if strategy.backoff not in ("linear", "exponential"):
        raise ValueError("retry.backoff must be 'linear' or 'exponential'")
    return strategy


class BaseSession(Generic[R]):
    """Provide common methods for setting curl options and reading info in sessions."""

    def __init__(
        self,
        *,
        headers: Optional[HeaderTypes] = None,
        cookies: Optional[CookieTypes] = None,
        auth: Optional[tuple[str, str]] = None,
        proxies: Optional[ProxySpec] = None,
        proxy: Optional[str] = None,
        proxy_auth: Optional[tuple[str, str]] = None,
        base_url: Optional[str] = None,
        params: Optional[dict[str, object]] = None,
        verify: bool = True,
        proxy_verify: Optional[Union[bool, str]] = None,
        timeout: Union[float, tuple[float, float]] = 30,
        trust_env: bool = True,
        allow_redirects: Union[bool, CurlFollow, str] = True,
        max_redirects: int = 30,
        retry: Optional[Union[int, RetryStrategy]] = 0,
        impersonate: Optional[Union[BrowserTypeLiteral, str, Fingerprint]] = None,
        ja3: Optional[str] = None,
        akamai: Optional[str] = None,
        perk: Optional[str] = None,
        extra_fp: Optional[Union[ExtraFingerprints, ExtraFpDict]] = None,
        default_headers: bool = True,
        default_encoding: Union[str, Callable[[bytes], str]] = "utf-8",
        curl_options: Optional[dict[CurlOpt, Any]] = None,
        curl_infos: Optional[list[object]] = None,
        http_version: Optional[Union[CurlHttpVersion, HttpVersionLiteral]] = None,
        debug: bool = False,
        interface: Optional[str] = None,
        dns: Optional[Union[str, list[str]]] = None,
        doh_url: Optional[str] = None,
        cert: Optional[Union[str, tuple[str, str]]] = None,
        response_class: Optional[type[R]] = None,
        discard_cookies: bool = False,
        raise_for_status: bool = False,
        cache: Optional[CacheSpec] = None,
    ):
        self.headers = Headers(headers)
        self._cookies = Cookies(cookies)  # guarded by @property
        self.auth = auth
        self.base_url = base_url
        self.params = params
        self.verify = verify
        self.proxy_verify = proxy_verify
        self.timeout = timeout
        self.trust_env = trust_env
        self.allow_redirects = allow_redirects
        self.max_redirects = max_redirects
        self.retry = _normalize_retry(retry)
        self.impersonate = impersonate
        self.ja3 = ja3
        self.akamai = akamai
        self.perk = perk
        self.extra_fp = extra_fp
        self.default_headers = default_headers
        self.default_encoding = default_encoding
        self.curl_options = curl_options or {}
        self.curl_infos = curl_infos or []
        self.http_version = http_version
        self.debug = debug
        self.interface = interface
        self.dns = dns
        self.doh_url = doh_url
        self.cert = cert
        self._cache = normalize_cache_backend(cache)

        if response_class is not None and issubclass(response_class, Response) is False:
            raise TypeError(
                "`response_class` must be a subclass of "
                "`curl_cffi.requests.models.Response`, "
                f"not of type `{response_class}`"
            )
        self.response_class = response_class or Response
        self.discard_cookies = discard_cookies
        self.raise_for_status = raise_for_status

        if proxy and proxies:
            raise TypeError("Cannot specify both 'proxy' and 'proxies'")
        if proxy:
            proxies = {"all": proxy}
        self.proxies: ProxySpec = proxies or {}
        self.proxy_auth = proxy_auth

        if self.base_url and not _is_absolute_url(self.base_url):
            raise ValueError("You need to provide an absolute url for 'base_url'")

        self._closed: bool = False
        self._share: Optional[CurlShare] = None
        # Look for requests environment configuration
        # and be compatible with cURL.
        if self.verify is True or self.verify is None:
            self.verify = (
                os.environ.get("REQUESTS_CA_BUNDLE")
                or os.environ.get("CURL_CA_BUNDLE")
                or self.verify
            )

    def _attach_share(self, curl: Curl) -> None:
        if self._share is not None:
            curl.setopt(CurlOpt.SHARE, self._share._curl_share)
            curl._share = self._share  # keep the share alive while in use

    def _parse_response(
        self,
        curl: Curl,
        buffer: BytesIO,
        header_buffer: BytesIO,
        default_encoding: Union[str, Callable[[bytes], str]],
        discard_cookies: bool,
    ) -> R:
        c = curl
        rsp = cast(R, self.response_class(c))
        rsp.url = cast(bytes, c.getinfo(CurlInfo.EFFECTIVE_URL)).decode()
        if buffer:
            rsp.content = buffer.getvalue()
        rsp.http_version = cast(int, c.getinfo(CurlInfo.HTTP_VERSION))
        rsp.status_code = cast(int, c.getinfo(CurlInfo.RESPONSE_CODE))
        rsp.ok = 200 <= rsp.status_code < 400
        header_lines = header_buffer.getvalue().splitlines()

        header_list: list[bytes] = []
        header_blocks: list[tuple[int, str, list[bytes]]] = []
        header_status = 0
        header_reason = ""
        for header_line in header_lines:
            if not header_line.strip():
                continue
            if header_line.startswith(b"HTTP/"):
                if header_status:
                    header_blocks.append((header_status, header_reason, header_list))
                try:
                    header_status = int(header_line.split(maxsplit=2)[1])
                except (IndexError, ValueError):
                    header_status = 0
                header_reason = c.get_reason_phrase(header_line).decode(
                    errors="replace"
                )
                # empty header list for new redirected response
                header_list = []
                continue
            if header_line.startswith(b" ") or header_line.startswith(b"\t"):
                header_list[-1] += header_line
                continue
            if b":" not in header_line:
                # Skip malformed lines so Headers does not hide the curl error.
                continue
            header_list.append(header_line)
        if header_status:
            header_blocks.append((header_status, header_reason, header_list))
        if header_blocks:
            _, rsp.reason, header_list = header_blocks[-1]
        rsp.headers = Headers(header_list)

        redirect_history = cast(list[bytes], c.getinfo(CurlInfo.REDIRECT_HISTORY))
        block_index = 0
        for item in redirect_history:
            try:
                status_bytes, history_url_bytes = item.split(b"\t", 1)
                history_status = int(status_bytes)
            except (TypeError, ValueError):
                continue

            history_url = history_url_bytes.decode(errors="replace")
            history_reason = ""
            history_headers = Headers()
            for index in range(block_index, len(header_blocks)):
                status, reason, headers = header_blocks[index]
                if status == history_status:
                    history_reason = reason
                    history_headers = Headers(headers)
                    block_index = index + 1
                    break

            history_response = cast(R, self.response_class(None))
            history_response.url = history_url
            history_response.status_code = history_status
            history_response.reason = history_reason
            history_response.ok = 200 <= history_status < 400
            history_response.headers = history_headers
            history_response.default_encoding = default_encoding
            rsp.history.append(history_response)

        # Response cookies - only from Set-Cookie headers
        rsp.cookies = Cookies()
        set_cookie_headers = rsp.headers.get_list("set-cookie")
        for set_cookie in set_cookie_headers:
            try:
                cookie = http.cookies.SimpleCookie()
                cookie.load(set_cookie)  # type: ignore
                for name, morsel in cookie.items():
                    rsp.cookies.set(
                        name,
                        morsel.coded_value,
                        domain=morsel.get("domain", ""),
                        path=morsel.get("path", "/"),
                        secure=bool(morsel.get("secure")),
                    )
            except Exception:
                continue

        # Session cookies - accepted changes from all responses in the transfer
        discard_cookies = discard_cookies or self.discard_cookies
        if not discard_cookies:
            changes = cast(list[bytes], c.getinfo(CurlInfo.COOKIECHANGES))
            self._cookies.update_cookies_from_curl_changes(changes)

        rsp.primary_ip = cast(bytes, c.getinfo(CurlInfo.PRIMARY_IP)).decode()
        rsp.primary_port = cast(int, c.getinfo(CurlInfo.PRIMARY_PORT))
        rsp.local_ip = cast(bytes, c.getinfo(CurlInfo.LOCAL_IP)).decode()
        rsp.local_port = cast(int, c.getinfo(CurlInfo.LOCAL_PORT))
        rsp.default_encoding = default_encoding
        rsp.elapsed = timedelta(seconds=cast(float, c.getinfo(CurlInfo.TOTAL_TIME)))
        rsp.redirect_count = cast(int, c.getinfo(CurlInfo.REDIRECT_COUNT))
        redirect_url_bytes = cast(bytes, c.getinfo(CurlInfo.REDIRECT_URL))
        try:
            rsp.redirect_url = redirect_url_bytes.decode()
        except UnicodeDecodeError:
            rsp.redirect_url = redirect_url_bytes.decode("latin-1")

        rsp.download_size = cast(int, c.getinfo(CurlInfo.SIZE_DOWNLOAD_T))
        rsp.upload_size = cast(int, c.getinfo(CurlInfo.SIZE_UPLOAD_T))
        rsp.header_size = cast(int, c.getinfo(CurlInfo.HEADER_SIZE))
        rsp.request_size = cast(int, c.getinfo(CurlInfo.REQUEST_SIZE))
        rsp.response_size = rsp.download_size + rsp.header_size

        # custom info options
        for info in self.curl_infos:
            rsp.infos[info] = c.getinfo(info)

        return rsp

    def _check_session_closed(self) -> None:
        if self._closed:
            raise SessionClosed("Session is closed, cannot send request.")

    def _cache_enabled(
        self,
        request,
        *,
        stream: Optional[bool],
        content_callback: Optional[Callable[..., object]],
    ) -> bool:
        return bool(
            self._cache
            and self._cache.should_cache_request(
                request,
                stream=bool(stream),
                content_callback=content_callback,
            )
        )

    def _retry_delay(self, attempt: int) -> float:
        strategy = self.retry
        if strategy.backoff == "exponential":
            delay = strategy.delay * (2 ** (attempt - 1))
        else:
            delay = strategy.delay * attempt
        if strategy.jitter:
            delay += random.uniform(0.0, strategy.jitter)
        return delay

    def build_request(
        self,
        method: HttpMethod,
        url: str,
        *,
        params: Optional[Union[dict, list, tuple]] = None,
        data: Optional[RequestData] = None,
        content: Optional[Union[str, bytes, bytearray]] = None,
        json: Optional[dict | list] = None,
        headers: Optional[HeaderTypes] = None,
        quote: Union[str, Literal[False]] = "",
    ) -> Request:
        """Build a request with the session params, base url and headers merged in.

        The request can be inspected or modified, then sent with ``send``. Headers
        that ``impersonate`` adds, like the browser's ``User-Agent``, are added when
        sending, so they aren't part of the request.

        Args:
            method: http method for the request: GET/POST/PUT/DELETE etc.
            url: url for the request.
            params: query string for the request.
            data: form values (dict/list/tuple) or binary data to send.
            content: str or bytes to send.
            json: json object to send.
            headers: headers to send, on top of the session headers.
            quote: Set characters to be quoted, i.e. percent-encoded, see
                ``request`` for details.

        Returns:
            A ``Request`` with ``body`` encoded as bytes, or None without a body.
        """
        if self.params:
            url = update_url_params(url, self.params)
        if params:
            url = update_url_params(url, params)
        if self.base_url:
            url = urljoin(self.base_url, url)
        if quote:
            url = quote_path_and_params(url, quote_str=quote)
        if quote is not False:
            url = requote_uri(url)

        encoding = headers.encoding if isinstance(headers, Headers) else None
        merged_headers = Headers(self.headers, encoding=encoding)
        merged_headers.update(headers)

        method = cast(HttpMethod, method.upper())
        body = None
        if content is not None or data is not None or json is not None:
            body = encode_request_body(data, content, json)
        # Only the type that ``request`` sets itself, libcurl adds the others.
        content_type = request_body_content_type(method, data, content, json)
        if content_type is not None and "Content-Type" not in merged_headers:
            merged_headers["Content-Type"] = content_type

        return Request(url, merged_headers, method, body)

    @property
    def cache_backend(self) -> Optional[CacheBackend]:
        """The configured cache backend, or None when caching is disabled."""
        return self._cache

    @property
    def cookies(self) -> Cookies:
        return self._cookies

    @cookies.setter
    def cookies(self, cookies: CookieTypes) -> None:
        # This ensures that the cookies property is always converted to Cookies.
        self._cookies = Cookies(cookies)


class Session(BaseSession[R]):
    """A request session, cookies and connections will be reused. This object is
    thread-safe, but it's recommended to use a separate session for each thread."""

    def __init__(
        self,
        curl: Optional[Curl] = None,
        thread: Optional[ThreadType] = None,
        use_thread_local_curl: bool = True,
        curl_share: Optional[CurlShare] = None,
        **kwargs: Unpack[BaseSessionParams[R]],
    ) -> None:
        """
        Parameters set in the ``__init__`` method will be overridden by the same
        parameter in request method.

        Args:
            curl: curl object to use in the session. If not provided, a new one will be
                created. Also, a fresh curl object will always be created when accessed
                from another thread.
            thread: thread engine to use for working with other thread implementations.
                choices: eventlet, gevent.
            curl_share: a ``CurlShare`` attached to every (thread-local) handle,
                to share the DNS and TLS session caches across threads. See the
                note in the docs on connection reuse across threads.
            headers: headers to use in the session.
            cookies: cookies to add in the session.
            auth: HTTP basic auth, a tuple of (username, password), only basic auth is
                supported.
            proxies: dict of proxies to use, prefer to use proxy if they are the same.
                format: ``{"http": proxy_url, "https": proxy_url}``.
            proxy: proxy to use, format: "http://proxy_url".
                Cannot be used with the above parameter.
            proxy_auth: HTTP basic auth for proxy, a tuple of (username, password).
            base_url: absolute url to use as base for relative urls.
            params: query string for the session.
            verify: whether to verify https certs, or a path to the CA bundle
                used to verify the destination.
            proxy_verify: whether to verify the HTTPS proxy, or a path to the CA
                bundle used to verify the proxy. Kept separate from ``verify``,
                so a private CA for the proxy cannot authenticate the
                destination.
            timeout: how many seconds to wait before giving up.
            trust_env: use http_proxy/https_proxy and other environments, default True.
            allow_redirects: whether to allow redirection. Can be a bool, a
                ``CurlFollow`` value, or the string ``"safe"``. Use
                ``CurlFollow.SAFE`` or ``"safe"`` to reject redirects to
                internal/private IP addresses (SSRF protection).
            max_redirects: max redirect counts, default 30, use -1 for unlimited.
            retry: number of retries or ``RetryStrategy`` for failed requests.
            impersonate: which browser version or fingerprint to impersonate
                in the session.
            ja3: ja3 string to impersonate in the session.
            akamai: akamai string to impersonate in the session.
            perk: perk string to impersonate in the session.
            extra_fp: extra fingerprints options, in complement to ja3 and akamai str.
            interface: interface name or local IP to bind to (bare IP = source address).
            dns: DNS server IP address or list of addresses. Requires c-ares.
            doh_url: DNS-over-HTTPS server url, e.g. https://1.1.1.1/dns-query.
            default_encoding: encoding for decoding response content if charset is not
                found in headers. Defaults to "utf-8". Can be set to a callable for
                automatic detection.
            cert: a tuple of (cert, key) filenames for client cert.
            response_class: A customized subtype of ``Response`` to use.
            raise_for_status: automatically raise an HTTPError for 4xx and 5xx
                status codes.

        Notes:
            This class can be used as a context manager.

        .. code-block:: python

            from curl_cffi.requests import Session

            with Session() as s:
                r = s.get("https://example.com")
        """
        super().__init__(**kwargs)
        self._thread = thread
        self._use_thread_local_curl = use_thread_local_curl
        self._websockets: WeakSet[WebSocket] = WeakSet[WebSocket]()
        self._share = curl_share
        if use_thread_local_curl:
            self._local = threading.local()
            if curl:
                self._is_customized_curl = True
                self._local.curl = curl
            else:
                self._is_customized_curl = False
                self._local.curl = Curl(debug=self.debug)
            self._attach_share(self._local.curl)
        else:
            self._curl = curl if curl else Curl(debug=self.debug)
            self._attach_share(self._curl)

    @property
    def curl(self):
        if self._use_thread_local_curl:
            if self._is_customized_curl:
                warnings.warn(
                    "Creating fresh curl handle in different thread.",
                    CurlCffiWarning,
                    stacklevel=2,
                )
            if not getattr(self._local, "curl", None):
                self._local.curl = Curl(debug=self.debug)
                self._attach_share(self._local.curl)
            return self._local.curl
        else:
            return self._curl

    def _run_blocking(self, fn: Callable[[], T]) -> T:
        """Run a blocking libcurl call without stalling the configured thread
        engine's event hub."""
        if self._thread == "eventlet":
            # see: https://eventlet.net/doc/threading.html
            import eventlet.tpool

            return eventlet.tpool.execute(fn)  # type: ignore
        if self._thread == "gevent":
            # see: https://www.gevent.org/api/gevent.threadpool.html
            import gevent

            return gevent.get_hub().threadpool.spawn(fn).get()  # type: ignore
        return fn()

    def __enter__(self):
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the session."""
        if self._closed:
            return

        self._closed = True

        try:
            # On a Session close, also close any live WebSockets
            for ws in self._websockets:
                with suppress(Exception):
                    ws.close(
                        WsCloseCode.GOING_AWAY, timeout=WebSocket.CLOSE_NOTIFY_SECS
                    )

        finally:
            # Ensure session is closed at the end.
            _ = self.curl.close()

    @contextmanager
    def stream(
        self,
        method: HttpMethod,
        url: str,
        **kwargs: Unpack[StreamRequestParams],
    ) -> Generator[R, None, None]:
        """Equivalent to ``with request(..., stream=True) as r:``"""
        rsp = self.request(method=method, url=url, **kwargs, stream=True)
        try:
            yield rsp
        finally:
            rsp.close()

    def ws_connect(
        self,
        url: str,
        on_message: Callable[[WebSocket, bytes | str], None] | None = None,
        on_error: Callable[[WebSocket, Exception], None] | None = None,
        on_open: Callable[[WebSocket], None] | None = None,
        on_close: Callable[[WebSocket, int, str], None] | None = None,
        on_data: Callable[[WebSocket, bytes, CurlWsFrame], None] | None = None,
        *,
        autoclose: bool = True,
        skip_utf8_validation: bool = False,
        ws_retry: WebSocketRetryStrategy | None = None,
        max_message_size: int = 4 * 1024 * 1024,
        params: (
            dict[str, object]
            | list[object]
            | tuple[str, int | list[str] | dict[str, str | int]]
            | None
        ) = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: tuple[str, str] | None = None,
        timeout: float | tuple[float, float] | NotSetType | None = NOT_SET,
        allow_redirects: bool | CurlFollow | str | None = None,
        max_redirects: int | None = None,
        proxies: ProxySpec | None = None,
        proxy: str | None = None,
        proxy_auth: tuple[str, str] | None = None,
        verify: bool | str | None = None,
        referer: str | None = None,
        accept_encoding: str | None = "gzip, deflate, br",
        impersonate: BrowserTypeLiteral | str | Fingerprint | None = None,
        ja3: str | None = None,
        akamai: str | None = None,
        perk: str | None = None,
        extra_fp: ExtraFingerprints | ExtraFpDict | None = None,
        default_headers: bool | None = None,
        quote: str | Literal[False] = "",
        http_version: CurlHttpVersion | HttpVersionLiteral | None = None,
        interface: str | None = None,
        dns: str | list[str] | None = None,
        doh_url: str | None = None,
        cert: str | tuple[str, str] | None = None,
        max_recv_speed: int = 0,
        curl_options: dict[CurlOpt, Any] | None = None,
    ) -> WebSocket:
        """Connects to a WebSocket URL using the session's configuration.

        libcurl automatically handles pings and pongs under the hood.
        Ref: https://curl.se/libcurl/c/libcurl-ws.html

        Args:
            url: The WebSocket URL to connect to.
            on_message: Message received callback: ``def on_message(ws, msg)``.
            on_error: Error callback: ``def on_error(ws, error)``.
            on_open: Open callback: ``def on_open(ws)``.
            on_close: Close callback: ``def on_close(ws, code, reason)``.
            on_data: Raw data frame callback: ``def on_data(ws, bytes, frame)``.
            autoclose: Whether to automatically close on CLOSE frame.
            skip_utf8_validation: Skips UTF-8 validation of text frames in
                ``run_forever()``, ``recv_str()``, and ``recv_json()``.
                When set, raise but don't close connection per RFC 6455 §8.1.
            ws_retry: Custom retry strategy for failed network receives.
            max_message_size: Maximum allowed message size in bytes (default ``4 MiB``).
            params: Query string parameters to attach to the handshake URL.
            headers: Handshake request headers (merges with session defaults).
            cookies: Handshake request cookies (merges with session defaults).
            auth: HTTP basic auth, a tuple of (username, password).
            timeout: Handshake connection phase timeout in seconds.
                ``None`` is clamped to ``MAX_HANDSHAKE_SECS`` (30s)
                because the handshake cannot be interrupted once started.
            allow_redirects: Allow redirects. Can be a bool, ``CurlFollow``, or "safe".
                Defaults to session's value (True).
            max_redirects: Max redirect counts. Defaults to the session's configured
                value (30 by default).
            proxies: Dictionary of proxies, e.g. ``{"http": proxy_url}``.
            proxy: Proxy URL. Cannot be used concurrently with `proxies`.
            proxy_auth: HTTP basic auth for proxy, a tuple of (username, password).
            verify: Whether to verify SSL/TLS certificates.
            referer: Shortcut for setting the HTTP Referer header.
            accept_encoding: Shortcut for setting the Accept-Encoding header.
            impersonate: Which browser version or fingerprint to impersonate.
            ja3: JA3 TLS client fingerprint string to impersonate.
            akamai: Akamai HTTP/2 fingerprint string to impersonate.
            perk: Perk fingerprint option to impersonate.
            extra_fp: Extra fingerprint options complementing ja3 and akamai.
            default_headers: Whether to set default browser headers.
                Defaults to session's value (True).
            quote: Quote (percent-encode) characters. Default safe string is
                ``!#$%&'()*+,/:;=?@[]~``. Set to a string to quote more, or ``False``
                to bypass automatic encoding.
            http_version: WebSockets are always bootstrapped over HTTP/1.1 (RFC 6455),
                so this option has no effect.
            interface: Interface name or local IP to bind to.
            dns: DNS server IP address or list of addresses. Requires c-ares.
            doh_url: DNS-over-HTTPS server url, e.g. https://1.1.1.1/dns-query.
            cert: Tuple of (cert, key) filenames for client certificate auth.
            max_recv_speed: Maximum receive speed in bytes per second.
            curl_options: Dictionary of extra low-level curl options to apply.

        Returns:
            WebSocket: A fully-connected synchronous WebSocket instance.

        Note:
            The ``WebSocket`` is NOT thread-safe, add your own locking
            or use ``AsyncWebSocket`` for concurrent sending and receiving.
        """
        self._check_session_closed()

        curl = self.curl.duphandle()
        _ = self.curl.reset()

        ws: WebSocket = WebSocket(
            curl=curl,
            autoclose=autoclose,
            skip_utf8_validation=skip_utf8_validation,
            ws_retry=ws_retry,
            max_message_size=max_message_size,
            on_message=on_message,
            on_error=on_error,
            on_open=on_open,
            on_close=on_close,
            on_data=on_data,
            debug=self.debug,
        )

        # Merge session headers
        if headers is not None:
            merged_headers: Headers = Headers(self.headers)
            merged_headers.update(headers)
            final_headers: Headers | None = merged_headers
        else:
            final_headers = self.headers if self.headers else None

        # Merge session cookies
        if cookies is not None:
            merged_cookies: Cookies = Cookies(self.cookies)
            merged_cookies.update(cookies)
            final_cookies: Cookies | None = merged_cookies
        else:
            final_cookies = self.cookies if self.cookies else None

        # perform() blocks this thread inside libcurl, so nothing runs
        # until it returns. An unbounded handshake is uninterruptible.
        # Therefore, None is clamped instead of being honoured.
        handshake_timeout: float | tuple[float, float] | NotSetType | None = (
            self.timeout if timeout is NOT_SET else timeout
        )
        if handshake_timeout is None:
            handshake_timeout = WebSocket.MAX_HANDSHAKE_SECS

        # Invoke connection with properly merged session attributes
        _ = ws.connect(
            url,
            base_url=self.base_url,
            base_params=self.params,
            params=params,
            headers=final_headers,
            cookies=final_cookies,
            auth=auth or self.auth,
            timeout=handshake_timeout,
            allow_redirects=(
                self.allow_redirects if allow_redirects is None else allow_redirects
            ),
            max_redirects=(
                self.max_redirects if max_redirects is None else max_redirects
            ),
            proxies=proxies,
            base_proxies=self.proxies,
            base_verify=self.verify,
            proxy=proxy,
            proxy_auth=proxy_auth or self.proxy_auth,
            verify=verify,
            referer=referer,
            accept_encoding=accept_encoding,
            impersonate=impersonate or self.impersonate,
            ja3=ja3 or self.ja3,
            akamai=akamai or self.akamai,
            perk=perk or self.perk,
            extra_fp=extra_fp or self.extra_fp,
            default_headers=(
                self.default_headers if default_headers is None else default_headers
            ),
            quote=quote,
            http_version=http_version or self.http_version,
            interface=interface or self.interface,
            dns=self.dns if dns is None else dns,
            doh_url=doh_url or self.doh_url,
            cert=cert or self.cert,
            max_recv_speed=max_recv_speed,
            curl_options={**self.curl_options, **(curl_options or {})},
        )

        try:
            # Sync cookies set during the upgrade handshake.
            if not self.discard_cookies:
                with suppress(CurlError):
                    self._cookies.update_cookies_from_curl_changes(
                        cast(list[bytes], curl.getinfo(CurlInfo.COOKIECHANGES))
                    )

            # Add the connection to the tracking WeakSet
            self._websockets.add(ws)
            return ws
        except BaseException:
            ws.terminate()
            raise

    def upkeep(self) -> int:
        return self.curl.upkeep()

    def _request_once(
        self,
        method: HttpMethod,
        url: str,
        params: Optional[
            Union[dict[str, object], list[object], tuple[object, ...]]
        ] = None,
        data: Optional[RequestData] = None,
        content: Optional[SyncRequestContent] = None,
        json: Optional[dict | list] = None,
        headers: Optional[HeaderTypes] = None,
        cookies: Optional[CookieTypes] = None,
        files: Optional[dict] = None,
        auth: Optional[tuple[str, str]] = None,
        timeout: Optional[Union[float, tuple[float, float], object]] = NOT_SET,
        allow_redirects: Optional[Union[bool, CurlFollow, str]] = None,
        max_redirects: Optional[int] = None,
        proxies: Optional[ProxySpec] = None,
        proxy: Optional[str] = None,
        proxy_auth: Optional[tuple[str, str]] = None,
        verify: Optional[bool] = None,
        proxy_verify: Optional[Union[bool, str]] = None,
        referer: Optional[str] = None,
        accept_encoding: Optional[str] = "gzip, deflate, br",
        content_callback: Optional[Callable[..., object]] = None,
        impersonate: Optional[Union[BrowserTypeLiteral, str, Fingerprint]] = None,
        ja3: Optional[str] = None,
        akamai: Optional[str] = None,
        perk: Optional[str] = None,
        extra_fp: Optional[Union[ExtraFingerprints, ExtraFpDict]] = None,
        default_headers: Optional[bool] = None,
        default_encoding: Union[str, Callable[[bytes], str]] = "utf-8",
        quote: Union[str, Literal[False]] = "",
        http_version: CurlHttpVersion | HttpVersionLiteral | None = None,
        interface: Optional[str] = None,
        dns: Optional[Union[str, list[str]]] = None,
        doh_url: Optional[str] = None,
        cert: Optional[Union[str, tuple[str, str]]] = None,
        stream: Optional[bool] = None,
        max_recv_speed: int = 0,
        multipart: Optional[CurlMime] = None,
        discard_cookies: bool = False,
        stream_buffer_chunks: int = DEFAULT_STREAM_BUFFER_CHUNKS,
        merge_session: bool = True,
    ) -> R:
        # clone a new curl instance for streaming response
        body: Optional[_StreamBody] = None
        if stream:
            c = self.curl.duphandle()
            _ = self.curl.reset()
            body = _StreamBody(c, self._run_blocking, stream_buffer_chunks)
        else:
            c = self.curl

        req, buffer, header_buffer = set_curl_options(
            c,
            method=method,
            url=url,
            params_list=[self.params if merge_session else None, params],
            base_url=self.base_url if merge_session else None,
            data=data,
            content=content,
            json=json,
            headers_list=[self.headers if merge_session else None, headers],
            cookies_list=[self._cookies, cookies],
            files=files,
            auth=auth or self.auth,
            timeout=self.timeout if timeout is NOT_SET else timeout,
            allow_redirects=(
                self.allow_redirects if allow_redirects is None else allow_redirects
            ),
            max_redirects=(
                self.max_redirects if max_redirects is None else max_redirects
            ),
            proxies_list=[self.proxies, proxies],
            proxy=proxy,
            proxy_auth=proxy_auth or self.proxy_auth,
            trust_env=self.trust_env,
            verify_list=[self.verify, verify],
            proxy_verify_list=[self.proxy_verify, proxy_verify],
            referer=referer,
            accept_encoding=accept_encoding,
            content_callback=content_callback,
            impersonate=impersonate or self.impersonate,
            ja3=ja3 or self.ja3,
            akamai=akamai or self.akamai,
            perk=perk or self.perk,
            extra_fp=extra_fp or self.extra_fp,
            default_headers=(
                self.default_headers if default_headers is None else default_headers
            ),
            quote=quote,
            http_version=http_version or self.http_version,
            interface=interface or self.interface,
            dns=self.dns if dns is None else dns,
            doh_url=doh_url or self.doh_url,
            stream=stream,
            max_recv_speed=max_recv_speed,
            multipart=multipart,
            cert=cert or self.cert,
            curl_options=self.curl_options,
            stream_writer=body.write if body is not None else None,
        )

        if self._cache_enabled(req, stream=stream, content_callback=content_callback):
            cached_response = self._cache.get(
                req,
                response_class=self.response_class,
            )  # type: ignore[union-attr]
            if cached_response is not None:
                if not (discard_cookies or self.discard_cookies):
                    self._cookies.update(cached_response.cookies)
                if self.raise_for_status:
                    cached_response.raise_for_status()
                # returns before perform(), so free the lists it attached
                c.clean_handles_and_buffers()
                c.reset()
                return cast(R, cached_response)

        if body is not None:

            def to_error(e: CurlError) -> RequestException:
                rsp = self._parse_response(
                    c, buffer, header_buffer, default_encoding, discard_cookies
                )
                rsp.request = req
                error = code2error(e.code, str(e))
                return error(str(e), e.code, rsp)

            try:
                body.start(to_error)
            except BaseException:
                body.close()
                raise
            rsp = self._parse_response(
                c, buffer, header_buffer, default_encoding, discard_cookies
            )
            rsp.request = req
            rsp._set_stream(body)
            if self.raise_for_status:
                try:
                    rsp.raise_for_status()
                except RequestException:
                    rsp.close()
                    raise
            return rsp
        else:
            try:
                self._run_blocking(c.perform)
            except CurlError as e:
                rsp = self._parse_response(
                    c, buffer, header_buffer, default_encoding, discard_cookies
                )
                rsp.request = req
                error = code2error(e.code, str(e))
                raise error(str(e), e.code, rsp) from e
            else:
                rsp = self._parse_response(
                    c, buffer, header_buffer, default_encoding, discard_cookies
                )
                rsp.request = req
                if self._cache_enabled(
                    req, stream=stream, content_callback=content_callback
                ):
                    self._cache.set(req, rsp)  # type: ignore[union-attr]
                if self.raise_for_status:
                    rsp.raise_for_status()
                return rsp
            finally:
                c.reset()

    def request(
        self,
        method: HttpMethod,
        url: str,
        params: Optional[Union[dict, list, tuple]] = None,
        data: Optional[RequestData] = None,
        content: Optional[SyncRequestContent] = None,
        json: Optional[dict | list] = None,
        headers: Optional[HeaderTypes] = None,
        cookies: Optional[CookieTypes] = None,
        files: Optional[dict] = None,
        auth: Optional[tuple[str, str]] = None,
        timeout: Optional[Union[float, tuple[float, float], object]] = NOT_SET,
        allow_redirects: Optional[Union[bool, CurlFollow, str]] = None,
        max_redirects: Optional[int] = None,
        proxies: Optional[ProxySpec] = None,
        proxy: Optional[str] = None,
        proxy_auth: Optional[tuple[str, str]] = None,
        verify: Optional[bool] = None,
        proxy_verify: Optional[Union[bool, str]] = None,
        referer: Optional[str] = None,
        accept_encoding: Optional[str] = "gzip, deflate, br",
        content_callback: Optional[Callable] = None,
        impersonate: Optional[Union[BrowserTypeLiteral, Fingerprint]] = None,
        ja3: Optional[str] = None,
        akamai: Optional[str] = None,
        perk: Optional[str] = None,
        extra_fp: Optional[Union[ExtraFingerprints, ExtraFpDict]] = None,
        default_headers: Optional[bool] = None,
        default_encoding: Union[str, Callable[[bytes], str], NotSetType] = NOT_SET,
        quote: Union[str, Literal[False]] = "",
        http_version: Optional[Union[CurlHttpVersion, HttpVersionLiteral]] = None,
        interface: Optional[str] = None,
        dns: Optional[Union[str, list[str]]] = None,
        doh_url: Optional[str] = None,
        cert: Optional[Union[str, tuple[str, str]]] = None,
        stream: Optional[bool] = None,
        max_recv_speed: int = 0,
        multipart: Optional[CurlMime] = None,
        discard_cookies: bool = False,
        stream_buffer_chunks: int = DEFAULT_STREAM_BUFFER_CHUNKS,
    ) -> R:
        """Send the request, see ``requests.request`` for details on parameters."""

        self._check_session_closed()
        _check_stream_buffer_chunks(stream, stream_buffer_chunks)

        if isinstance(default_encoding, NotSetType):
            default_encoding = self.default_encoding

        return self._send_with_retry(
            lambda: self._request_once(
                method=method,
                url=url,
                params=params,
                data=data,
                content=content,
                json=json,
                headers=headers,
                cookies=cookies,
                files=files,
                auth=auth,
                timeout=timeout,
                allow_redirects=allow_redirects,
                max_redirects=max_redirects,
                proxies=proxies,
                proxy=proxy,
                proxy_auth=proxy_auth,
                verify=verify,
                proxy_verify=proxy_verify,
                referer=referer,
                accept_encoding=accept_encoding,
                content_callback=content_callback,
                impersonate=impersonate,
                ja3=ja3,
                akamai=akamai,
                perk=perk,
                extra_fp=extra_fp,
                default_headers=default_headers,
                default_encoding=default_encoding,
                quote=quote,
                http_version=http_version,
                interface=interface,
                dns=dns,
                doh_url=doh_url,
                cert=cert,
                stream=stream,
                max_recv_speed=max_recv_speed,
                multipart=multipart,
                discard_cookies=discard_cookies,
                stream_buffer_chunks=stream_buffer_chunks,
            ),
            data,
            content,
        )

    def send(self, request: Request, **kwargs: Unpack[SendParams]) -> R:
        """Send a request, usually one created by ``build_request``.

        The url, headers and body are sent as they are: session params, base url
        and headers are not merged again, and the url isn't quoted again. Session
        cookies and transfer settings still apply.

        Args:
            request: the request to send.
            **kwargs: transfer options, see ``request`` for details.
        """
        self._check_session_closed()
        _check_stream_buffer_chunks(
            kwargs.get("stream"),
            kwargs.get("stream_buffer_chunks", DEFAULT_STREAM_BUFFER_CHUNKS),
        )
        kwargs.setdefault("default_encoding", self.default_encoding)

        return self._send_with_retry(
            lambda: self._request_once(
                method=cast(HttpMethod, request.method),
                url=request.url,
                headers=request.headers,
                # A BytesIO body gets no Content-Type, only the request's own.
                data=None if request.body is None else BytesIO(request.body),
                quote=False,
                merge_session=False,
                **kwargs,
            )
        )

    def _send_with_retry(
        self,
        send_once: Callable[[], R],
        data: Optional[RequestData] = None,
        content: Optional[SyncRequestContent] = None,
    ) -> R:
        body = content if content is not None else data
        body_position = _capture_body_position(data, content)
        strategy = self.retry
        for attempt in range(strategy.count + 1):
            if attempt > 0:
                _rewind_body(body, body_position)
            try:
                return send_once()
            except RequestException:
                # don't carry a half-configured handle into the next request
                self.curl.clean_handles_and_buffers()
                self.curl.reset()
                if attempt == strategy.count:
                    raise
                delay = self._retry_delay(attempt + 1)
                if delay:
                    time.sleep(delay)
            except BaseException:
                self.curl.clean_handles_and_buffers()
                self.curl.reset()
                raise

    def head(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="HEAD", url=url, **kwargs)

    def get(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="GET", url=url, **kwargs)

    def post(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="POST", url=url, **kwargs)

    def put(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="PUT", url=url, **kwargs)

    def patch(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="PATCH", url=url, **kwargs)

    def delete(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="DELETE", url=url, **kwargs)

    def options(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="OPTIONS", url=url, **kwargs)

    def trace(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="TRACE", url=url, **kwargs)

    def query(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return self.request(method="QUERY", url=url, **kwargs)


class AsyncSession(BaseSession[R]):
    """An async request session, cookies and connections will be reused."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        async_curl: AsyncCurl | None = None,
        max_clients: int = 10,
        curl_share: Optional[CurlShare] = None,
        **kwargs: Unpack[BaseSessionParams[R]],
    ) -> None:
        """
        Parameters set in the ``__init__`` method are overridden by the same parameter
        in request method.

        Parameters:
            loop: loop to use, if not provided, the running loop will be used.
            async_curl: [AsyncCurl](/api/curl_cffi#curl_cffi.AsyncCurl) object to use.
            max_clients: maximum curl handles to use in the session,
                this will affect the concurrency ratio. WebSockets count
                against this limit for their connection lifetime.
            curl_share: a ``CurlShare`` attached to every pooled handle, to share
                the DNS and TLS session caches across the handles in the pool.
            headers: headers to use in the session.
            cookies: cookies to add in the session.
            auth: HTTP basic auth, a tuple of (username, password), only basic auth is
                supported.
            proxies: dict of proxies to use, prefer to use ``proxy`` if they are the
                same. format: ``{"http": proxy_url, "https": proxy_url}``.
            proxy: proxy to use, format: "http://proxy_url".
                Cannot be used with the above parameter.
            proxy_auth: HTTP basic auth for proxy, a tuple of (username, password).
            base_url: absolute url to use for relative urls.
            params: query string for the session.
            verify: whether to verify https certs, or a path to the CA bundle
                used to verify the destination.
            proxy_verify: whether to verify the HTTPS proxy, or a path to the
                CA bundle used to verify the proxy. Kept separate from
                ``verify``.
            timeout: how many seconds to wait before giving up.
            trust_env: use http_proxy/https_proxy and other environments, default True.
            allow_redirects: whether to allow redirection. Can be a bool, a
                ``CurlFollow`` value, or the string ``"safe"``. Use
                ``CurlFollow.SAFE`` or ``"safe"`` to reject redirects to
                internal/private IP addresses (SSRF protection).
            max_redirects: max redirect counts, default 30, use -1 for unlimited.
            retry: number of retries or ``RetryStrategy`` for failed requests.
            impersonate: which browser version or fingerprint to impersonate
                in the session.
            ja3: ja3 string to impersonate in the session.
            akamai: akamai string to impersonate in the session.
            perk: perk string to impersonate in the session.
            extra_fp: extra fingerprints options, in complement to ja3 and akamai str.
            default_encoding: encoding for decoding response content if charset is not
                found in headers. Defaults to "utf-8". Can be set to a callable for
                automatic detection.
            cert: a tuple of (cert, key) filenames for client cert.
            response_class: A customized subtype of ``Response`` to use.
            raise_for_status: automatically raise an HTTPError for 4xx and 5xx
                status codes.

        Notes:
            This class can be used as a context manager, and it's recommended to use via
            ``async with``.
            However, unlike aiohttp, it is not required to use ``with``.

        .. code-block:: python

            from curl_cffi.requests import AsyncSession

            # recommended.
            async with AsyncSession() as s:
                r = await s.get("https://example.com")

            s = AsyncSession()  # it also works.
        """
        if kwargs.get("cache") is not None:
            raise NotImplementedError(
                "AsyncSession does not support cache yet because CacheBackend I/O "
                "is blocking."
            )

        super().__init__(**kwargs)
        self._loop: asyncio.AbstractEventLoop | None = loop
        self._acurl: AsyncCurl | None = async_curl
        self._owns_acurl: bool = async_curl is None
        self.max_clients: int = max_clients
        self._share = curl_share
        self._websockets: WeakSet[AsyncWebSocket] = WeakSet[AsyncWebSocket]()
        self._pending_ws_connects = 0
        self.init_pool()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """Returns a reference to event loop."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        return self._loop

    @property
    def acurl(self) -> AsyncCurl:
        if self._acurl is None:
            self._acurl = AsyncCurl(loop=self.loop)
        return self._acurl

    def init_pool(self):
        self.pool: asyncio.LifoQueue[Curl | None] = asyncio.LifoQueue(self.max_clients)
        while True:
            try:
                self.pool.put_nowait(None)
            except asyncio.QueueFull:
                break

    async def pop_curl(self) -> Curl:
        """Get a Curl handle from the pool or create one if None.

        Returns:
            Curl: Fresh Curl handle.

        Raises:
            ``RequestException``: All curl handles are held by live WebSockets.
        """
        # If all Curl pool handles are consumed by WebSockets, raise an error.
        if (
            len(self._websockets) + self._pending_ws_connects >= self.max_clients
            and self.pool.empty()
        ):
            raise RequestException(
                f"All {self.max_clients} curl handles are held by live WebSockets. "
                + "Close one, or raise max_clients."
            )

        curl: Curl | None = await self.pool.get()
        if curl is None:
            curl = Curl(cacert=self.acurl._cacert, debug=self.debug)
            self._attach_share(curl)
        return curl

    def push_curl(self, curl: Curl | None) -> None:
        with suppress(asyncio.QueueFull):
            self.pool.put_nowait(curl)

    async def __aenter__(self):  # TODO: -> Self
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()
        return None

    async def close(self) -> None:
        """Close the session."""
        # If the session is already closed, don't close again.
        if self._closed:
            return

        self._closed = True

        try:
            # On a session close, also close any live WebSockets.
            if self._websockets:
                _ = await asyncio.gather(
                    *(
                        ws.close(
                            WsCloseCode.GOING_AWAY,
                            timeout=AsyncWebSocket.CLOSE_NOTIFY_SECS,
                        )
                        for ws in self._websockets
                    ),
                    return_exceptions=True,
                )

            if self._owns_acurl:
                await self.acurl.close()

        finally:
            # Ensure that the session is always closed.
            while True:
                try:
                    curl: Curl | None = self.pool.get_nowait()
                except asyncio.QueueEmpty:
                    break

                if curl:
                    with suppress(Exception):
                        curl.close()

    async def upkeep(self) -> list[int]:
        """
        Performs connection upkeep for all idle connections in the pool.

        This is done by calling `curl_easy_upkeep` on each underlying curl handle.
        This function can be used to keep connections alive. For example, HTTP/2
        connections can be kept alive by sending PING frames.

        Returns:
            A list of curl return codes from `curl_easy_upkeep`.
        """
        self._check_session_closed()

        pooled_curls = []
        tasks = []
        while True:
            try:
                curl = self.pool.get_nowait()
            except asyncio.QueueEmpty:
                break
            pooled_curls.append(curl)
            if curl:
                tasks.append(self.loop.run_in_executor(None, curl.upkeep))

        try:
            return list(await asyncio.gather(*tasks))
        finally:
            for curl in pooled_curls:
                self.push_curl(curl)

    def release_curl(self, curl: Curl) -> None:
        if not self._closed:
            # Remove the handle first: removing a transfer that is still running
            # makes libcurl call the debug callback, whose handle must still exist.
            self.acurl.remove_handle(curl)
            curl.clean_handles_and_buffers()
            curl.reset()
            self.push_curl(curl)
        else:
            curl.close()

    @asynccontextmanager
    async def stream(
        self,
        method: HttpMethod,
        url: str,
        **kwargs: Unpack[StreamRequestParams],
    ) -> AsyncGenerator[R, None]:
        """Equivalent to ``async with request(..., stream=True) as r:``"""
        rsp = await self.request(method=method, url=url, **kwargs, stream=True)
        try:
            yield rsp
        finally:
            await rsp.aclose()

    def ws_connect(
        self,
        url: str,
        autoclose: bool = True,
        params: dict[str, object] | list[object] | tuple[object, ...] | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: tuple[str, str] | None = None,
        timeout: float | tuple[float, float] | NotSetType | None = NOT_SET,
        allow_redirects: bool | CurlFollow | str | None = None,
        max_redirects: int | None = None,
        proxies: ProxySpec | None = None,
        proxy: str | None = None,
        proxy_auth: tuple[str, str] | None = None,
        verify: bool | str | None = None,
        referer: str | None = None,
        accept_encoding: str | None = "gzip, deflate, br",
        impersonate: BrowserTypeLiteral | str | Fingerprint | None = None,
        ja3: str | None = None,
        akamai: str | None = None,
        perk: str | None = None,
        extra_fp: ExtraFingerprints | ExtraFpDict | None = None,
        default_headers: bool | None = None,
        quote: str | Literal[False] = "",
        http_version: CurlHttpVersion | HttpVersionLiteral | None = None,
        interface: str | None = None,
        dns: str | list[str] | None = None,
        doh_url: str | None = None,
        cert: str | tuple[str, str] | None = None,
        max_recv_speed: int = 0,
        recv_queue_size: int = 64,
        send_queue_size: int = 32,
        max_send_batch_size: int = 64,
        coalesce_frames: bool = False,
        ws_retry: WebSocketRetryStrategy | None = None,
        recv_time_slice: float = 0.01,
        send_time_slice: float = 0.01,
        max_message_size: int = 4 * 1024 * 1024,
        drain_on_error: bool = False,
        block_on_recv_queue_full: bool = True,
        curl_options: dict[CurlOpt, Any] | None = None,
        *,
        skip_utf8_validation: bool = False,
    ) -> AsyncWebSocketContext:
        """Connects to a WebSocket.

        Args:
            url: The WebSocket URL to connect to (e.g. ``wss://echo.websocket.org``).
            autoclose: Whether to automatically close on CLOSE frame.
            skip_utf8_validation: Skips UTF-8 validation of text frames in
                ``recv_str()``, and ``recv_json()``. When set, raise an error
                but don't close the connection as per RFC 6455 §8.1.
            params: Query string parameters to attach to the handshake URL.
            headers: Handshake request headers (merges with session defaults).
            cookies: Handshake request cookies (merges with session defaults).
            auth: HTTP basic auth, a tuple of (username, password).
                Only basic auth is supported.
            timeout: Handshake connection phase timeout in seconds.
                ``None`` is clamped to ``MAX_HANDSHAKE_SECS`` (30s)
                because the handshake cannot be interrupted once started.
            allow_redirects: Whether to allow redirection. Can be a bool, a
                ``CurlFollow`` value, or the string ``"safe"``. Use
                ``CurlFollow.SAFE`` or ``"safe"`` to reject redirects to
                internal/private IP addresses (SSRF protection).
            max_redirects: Max redirect counts, default 30, use -1 for unlimited.
            proxies: Dict of proxies to use, prefer to use ``proxy`` if they are the
                same. format: ``{"http": proxy_url, "https": proxy_url}``.
            proxy: Proxy to use, format: ``http://user@pass:proxy_url``.
                Can't be used with `proxies` parameter.
            proxy_auth: HTTP basic auth for proxy, a tuple of (username, password).
            verify: Whether to verify SSL/TLS certificates.
            referer: Shortcut for setting the HTTP Referer header.
            accept_encoding: Shortcut for setting the Accept-Encoding header.
            impersonate: Which browser version or fingerprint to impersonate.
            ja3: JA3 string to impersonate.
            akamai: Akamai HTTP/2 fingerprint string to impersonate.
            perk: Perk fingerprint option to impersonate.
            extra_fp: Extra fingerprints options, in complement to ja3 and akamai str.
            default_headers: Whether to set default browser headers.
            quote: Quote (percent-encode) characters. Default safe string is
                ``!#$%&'()*+,/:;=?@[]~``. Set to a string to quote more, or ``False``
                to bypass automatic encoding.
            http_version: WebSockets are always bootstrapped over HTTP/1.1 (RFC 6455),
                so this option has no effect.
            interface: Interface name or local IP to bind to (bare IP = source address).
            dns: DNS server IP address or list of addresses. Requires c-ares.
            doh_url: DNS-over-HTTPS server url, e.g. https://1.1.1.1/dns-query.
            cert: A tuple of (cert, key) filenames for client cert.
            max_recv_speed: Maximum receive speed, bytes per second.
            recv_queue_size: The maximum number of incoming WebSocket
                messages to buffer internally. This queue stores messages received by
                the Curl socket that are waiting to be consumed on calling ``recv()``.
            send_queue_size: The maximum number of outgoing WebSocket
                messages to buffer before applying network backpressure. When you call
                ``send()`` the message is placed in this queue and transmitted when
                the Curl socket is next available for sending.
            coalesce_frames: When enabled, multiple outgoing messages in the send queue
                can be merged into a single message for improved throughput.
                Defaults to ``False``.
                This is an optional power-user optimization, which breaks frame
                boundaries and merges multiple frame payloads together. It should
                only be used when the application protocol is designed to handle
                concatenated data streams. See online docs before use.
            max_send_batch_size: The max batch size when ``coalesce_frames`` is used.
            ws_retry (WebSocketRetryStrategy): Retry policy for WebSocket messages.
            recv_time_slice: The maximum duration (in seconds) to process incoming
                messages before yielding to the event loop.
                Defaults to ``0.01`` (10ms).
            send_time_slice: The maximum duration (in seconds) to process outgoing
                messages before yielding to the event loop.
                Defaults to ``0.01`` (10ms).
            max_message_size: Maximum allowed message size in bytes (default ``4 MiB``).
            drain_on_error: When a connection error occurs, attempt to consume all the
                buffered received messages first, before raising the error. Otherwise,
                raise it immediately, discarding the buffered messages (the default).
            block_on_recv_queue_full: When the receive queue is full, receiving is
                paused for backpressure. When this option is disabled, the connection
                is immediately failed instead. The message that caused the overflow is
                not delivered; any messages already buffered can still be drained
                if ``drain_on_error`` is also set.
            curl_options: Dictionary of extra low-level curl options to apply.

        Documentation:
            https://curl-cffi.readthedocs.io/en/latest/websockets.html
        """

        async def _connect_coro() -> AsyncWebSocket:
            self._check_session_closed()

            curl: Curl = await self.pop_curl()

            # The handshake runs perform() on a worker thread, which cannot be
            # interrupted -- cancelling stops the await but shutdown still joins
            # the thread. So None is clamped instead of being honoured.
            handshake_timeout: float | tuple[float, float] | NotSetType | None = (
                self.timeout if timeout is NOT_SET else timeout
            )
            if handshake_timeout is None:
                handshake_timeout = AsyncWebSocket.MAX_HANDSHAKE_SECS

            try:
                _ = set_curl_options(
                    curl=curl,
                    method="GET",
                    url=url,
                    base_url=self.base_url,
                    params_list=[self.params, params],
                    headers_list=[self.headers, headers],
                    cookies_list=[self.cookies, cookies],
                    auth=auth or self.auth,
                    timeout=handshake_timeout,
                    allow_redirects=(
                        self.allow_redirects
                        if allow_redirects is None
                        else allow_redirects
                    ),
                    max_redirects=(
                        self.max_redirects if max_redirects is None else max_redirects
                    ),
                    proxies_list=[self.proxies, proxies],
                    proxy=proxy,
                    proxy_auth=proxy_auth or self.proxy_auth,
                    verify_list=[self.verify, verify],
                    proxy_verify_list=[self.proxy_verify, None],
                    referer=referer,
                    accept_encoding=accept_encoding,
                    impersonate=impersonate or self.impersonate,
                    ja3=ja3 or self.ja3,
                    akamai=akamai or self.akamai,
                    extra_fp=extra_fp or self.extra_fp,
                    default_headers=(
                        self.default_headers
                        if default_headers is None
                        else default_headers
                    ),
                    quote=quote,
                    http_version=http_version or self.http_version,
                    interface=interface or self.interface,
                    dns=self.dns if dns is None else dns,
                    doh_url=doh_url or self.doh_url,
                    max_recv_speed=max_recv_speed,
                    cert=cert or self.cert,
                    curl_options={**self.curl_options, **(curl_options or {})},
                    perk=perk or self.perk,
                )
                _ = curl.setopt(CurlOpt.TCP_NODELAY, 1)
                _ = curl.setopt(
                    CurlOpt.CONNECT_ONLY,
                    2,  # https://curl.se/docs/websocket.html
                )
            except BaseException:
                curl.close()
                self.push_curl(None)
                raise

            ws: AsyncWebSocket = AsyncWebSocket(
                cast(AsyncSession[Response], self),
                curl,
                autoclose=autoclose,
                skip_utf8_validation=skip_utf8_validation,
                recv_queue_size=recv_queue_size,
                send_queue_size=send_queue_size,
                max_send_batch_size=max_send_batch_size,
                coalesce_frames=coalesce_frames,
                ws_retry=ws_retry,
                recv_time_slice=recv_time_slice,
                send_time_slice=send_time_slice,
                max_message_size=max_message_size,
                drain_on_error=drain_on_error,
                block_on_recv_queue_full=block_on_recv_queue_full,
                debug=self.debug,
            )

            # Count handshakes for pool exhaustion, but only expose connected
            # WebSockets to close(): the worker still owns this Curl handle.
            self._pending_ws_connects += 1
            perform: asyncio.Future[None] | None = None

            def close_after_perform(future: asyncio.Future[None]) -> None:
                with suppress(BaseException):
                    future.result()
                curl.close()

            try:
                perform = self.loop.run_in_executor(None, curl.perform)
                _ = await asyncio.shield(perform)
                self._check_session_closed()
            except BaseException:
                if perform is not None and not perform.done():
                    perform.add_done_callback(close_after_perform)
                else:
                    curl.close()
                if not self._closed:
                    self.push_curl(None)
                raise
            finally:
                self._pending_ws_connects -= 1

            self._websockets.add(ws)

            # Start the background I/O tasks
            try:
                # Sync cookies set during the upgrade handshake.
                if not self.discard_cookies:
                    with suppress(CurlError):
                        self._cookies.update_cookies_from_curl_changes(
                            cast(list[bytes], curl.getinfo(CurlInfo.COOKIECHANGES))
                        )

                # pylint: disable-next=protected-access
                ws._start_io_tasks()  # pyright: ignore[reportPrivateUsage]
            except BaseException:
                ws.terminate()
                self._websockets.discard(ws)
                raise

            return ws

        return AsyncWebSocketContext(_connect_coro())

    async def _request_once(
        self,
        method: HttpMethod,
        url: str,
        params: Optional[Union[dict, list, tuple]] = None,
        data: Optional[RequestData] = None,
        content: Optional[RequestContent] = None,
        json: Optional[dict | list] = None,
        headers: Optional[HeaderTypes] = None,
        cookies: Optional[CookieTypes] = None,
        files: Optional[dict] = None,
        auth: Optional[tuple[str, str]] = None,
        timeout: Optional[Union[float, tuple[float, float], object]] = NOT_SET,
        allow_redirects: Optional[Union[bool, CurlFollow, str]] = None,
        max_redirects: Optional[int] = None,
        proxies: Optional[ProxySpec] = None,
        proxy: Optional[str] = None,
        proxy_auth: Optional[tuple[str, str]] = None,
        verify: Optional[bool] = None,
        proxy_verify: Optional[Union[bool, str]] = None,
        referer: Optional[str] = None,
        accept_encoding: Optional[str] = "gzip, deflate, br",
        content_callback: Optional[Callable] = None,
        impersonate: Optional[Union[BrowserTypeLiteral, str, Fingerprint]] = None,
        ja3: Optional[str] = None,
        akamai: Optional[str] = None,
        perk: Optional[str] = None,
        extra_fp: Optional[Union[ExtraFingerprints, ExtraFpDict]] = None,
        default_headers: Optional[bool] = None,
        default_encoding: Union[str, Callable[[bytes], str]] = "utf-8",
        quote: Union[str, Literal[False]] = "",
        http_version: Optional[Union[CurlHttpVersion, HttpVersionLiteral]] = None,
        interface: Optional[str] = None,
        dns: Optional[Union[str, list[str]]] = None,
        doh_url: Optional[str] = None,
        cert: Optional[Union[str, tuple[str, str]]] = None,
        stream: Optional[bool] = None,
        max_recv_speed: int = 0,
        multipart: Optional[CurlMime] = None,
        discard_cookies: bool = False,
        stream_buffer_chunks: int = DEFAULT_STREAM_BUFFER_CHUNKS,
        merge_session: bool = True,
    ) -> R:
        curl = await self.pop_curl()
        async_reader: _AsyncIterableReader | None = None
        request_content = content
        if isinstance(content, AsyncIterable):
            async_reader = _AsyncIterableReader(content, curl)
            request_content = cast(SyncRequestContent, async_reader)
        body = (
            _AsyncStreamBody(curl, self.acurl, stream_buffer_chunks) if stream else None
        )
        try:
            req, buffer, header_buffer = set_curl_options(
                curl=curl,
                method=method,
                url=url,
                params_list=[self.params if merge_session else None, params],
                base_url=self.base_url if merge_session else None,
                data=data,
                content=request_content,
                json=json,
                headers_list=[self.headers if merge_session else None, headers],
                cookies_list=[self.cookies, cookies],
                files=files,
                auth=auth or self.auth,
                timeout=self.timeout if timeout is NOT_SET else timeout,
                allow_redirects=(
                    self.allow_redirects if allow_redirects is None else allow_redirects
                ),
                max_redirects=(
                    self.max_redirects if max_redirects is None else max_redirects
                ),
                proxies_list=[self.proxies, proxies],
                proxy=proxy,
                proxy_auth=proxy_auth or self.proxy_auth,
                trust_env=self.trust_env,
                verify_list=[self.verify, verify],
                proxy_verify_list=[self.proxy_verify, proxy_verify],
                referer=referer,
                accept_encoding=accept_encoding,
                content_callback=content_callback,
                impersonate=impersonate or self.impersonate,
                ja3=ja3 or self.ja3,
                akamai=akamai or self.akamai,
                perk=perk or self.perk,
                extra_fp=extra_fp or self.extra_fp,
                default_headers=(
                    self.default_headers if default_headers is None else default_headers
                ),
                quote=quote,
                http_version=http_version or self.http_version,
                interface=interface or self.interface,
                dns=self.dns if dns is None else dns,
                doh_url=doh_url or self.doh_url,
                stream=stream,
                max_recv_speed=max_recv_speed,
                multipart=multipart,
                cert=cert or self.cert,
                curl_options=self.curl_options,
                stream_writer=body.write if body is not None else None,
            )
        # Catch BaseException so asyncio.CancelledError also returns the handle.
        except BaseException:
            self.release_curl(curl)
            raise
        if async_reader is not None:
            async_reader.start()
        if body is not None:

            def to_error(e: CurlError) -> RequestException:
                rsp = self._parse_response(
                    curl, buffer, header_buffer, default_encoding, discard_cookies
                )
                rsp.request = req
                error = code2error(e.code, str(e))
                return error(str(e), e.code, rsp)

            async def finish() -> None:
                try:
                    if async_reader is not None:
                        await async_reader.close()
                finally:
                    self.release_curl(curl)

            try:
                await body.start(to_error, finish)
            except BaseException:
                await body.aclose()
                raise
            rsp = self._parse_response(
                curl, buffer, header_buffer, default_encoding, discard_cookies
            )
            rsp.request = req
            rsp._set_stream(body)
            if self.raise_for_status:
                try:
                    rsp.raise_for_status()
                except RequestException:
                    await rsp.aclose()
                    raise
            return rsp
        else:
            try:
                task = self.acurl.add_handle(curl)
                await task
            except CurlError as e:
                rsp = self._parse_response(
                    curl, buffer, header_buffer, default_encoding, discard_cookies
                )
                rsp.request = req
                error = code2error(e.code, str(e))
                raise error(str(e), e.code, rsp) from e
            else:
                rsp = self._parse_response(
                    curl, buffer, header_buffer, default_encoding, discard_cookies
                )
                rsp.request = req
                if self.raise_for_status:
                    rsp.raise_for_status()
                return rsp
            finally:
                try:
                    if async_reader is not None:
                        await async_reader.close()
                finally:
                    self.release_curl(curl)

    async def request(
        self,
        method: HttpMethod,
        url: str,
        params: Optional[
            Union[dict[str, str], list[tuple[str, str]], tuple[tuple[str, str], ...]]
        ] = None,
        data: Optional[RequestData] = None,
        content: Optional[RequestContent] = None,
        json: Optional[Union[dict[str, Any], list[Any]]] = None,
        headers: Optional[HeaderTypes] = None,
        cookies: Optional[CookieTypes] = None,
        files: Optional[dict[str, Any]] = None,
        auth: Optional[tuple[str, str]] = None,
        timeout: Optional[Union[float, tuple[float, float], object]] = NOT_SET,
        allow_redirects: Optional[Union[bool, CurlFollow, str]] = None,
        max_redirects: Optional[int] = None,
        proxies: Optional[ProxySpec] = None,
        proxy: Optional[str] = None,
        proxy_auth: Optional[tuple[str, str]] = None,
        verify: Optional[bool] = None,
        proxy_verify: Optional[Union[bool, str]] = None,
        referer: Optional[str] = None,
        accept_encoding: Optional[str] = "gzip, deflate, br",
        content_callback: Optional[Callable[..., Any]] = None,
        impersonate: Optional[Union[BrowserTypeLiteral, Fingerprint]] = None,
        ja3: Optional[str] = None,
        akamai: Optional[str] = None,
        perk: Optional[str] = None,
        extra_fp: Optional[Union[ExtraFingerprints, ExtraFpDict]] = None,
        default_headers: Optional[bool] = None,
        default_encoding: Union[str, Callable[[bytes], str], NotSetType] = NOT_SET,
        quote: Union[str, Literal[False]] = "",
        http_version: Optional[Union[CurlHttpVersion, HttpVersionLiteral]] = None,
        interface: Optional[str] = None,
        dns: Optional[Union[str, list[str]]] = None,
        doh_url: Optional[str] = None,
        cert: Optional[Union[str, tuple[str, str]]] = None,
        stream: Optional[bool] = None,
        max_recv_speed: int = 0,
        multipart: Optional[CurlMime] = None,
        discard_cookies: bool = False,
        stream_buffer_chunks: int = DEFAULT_STREAM_BUFFER_CHUNKS,
    ) -> R:
        """Send the request, see ``curl_cffi.requests.request`` for details on args."""

        self._check_session_closed()
        _check_stream_buffer_chunks(stream, stream_buffer_chunks)

        if isinstance(default_encoding, NotSetType):
            default_encoding = self.default_encoding

        return await self._send_with_retry(
            lambda: self._request_once(
                method=method,
                url=url,
                params=params,
                data=data,
                content=content,
                json=json,
                headers=headers,
                cookies=cookies,
                files=files,
                auth=auth,
                timeout=timeout,
                allow_redirects=allow_redirects,
                max_redirects=max_redirects,
                proxies=proxies,
                proxy=proxy,
                proxy_auth=proxy_auth,
                verify=verify,
                proxy_verify=proxy_verify,
                referer=referer,
                accept_encoding=accept_encoding,
                content_callback=content_callback,
                impersonate=impersonate,
                ja3=ja3,
                akamai=akamai,
                perk=perk,
                extra_fp=extra_fp,
                default_headers=default_headers,
                default_encoding=default_encoding,
                quote=quote,
                http_version=http_version,
                interface=interface,
                dns=dns,
                doh_url=doh_url,
                cert=cert,
                stream=stream,
                max_recv_speed=max_recv_speed,
                multipart=multipart,
                discard_cookies=discard_cookies,
                stream_buffer_chunks=stream_buffer_chunks,
            ),
            data,
            content,
        )

    async def send(self, request: Request, **kwargs: Unpack[SendParams]) -> R:
        """Send a request, usually one created by ``build_request``.

        The url, headers and body are sent as they are: session params, base url
        and headers are not merged again, and the url isn't quoted again. Session
        cookies and transfer settings still apply.

        Args:
            request: the request to send.
            **kwargs: transfer options, see ``request`` for details.
        """
        self._check_session_closed()
        _check_stream_buffer_chunks(
            kwargs.get("stream"),
            kwargs.get("stream_buffer_chunks", DEFAULT_STREAM_BUFFER_CHUNKS),
        )
        kwargs.setdefault("default_encoding", self.default_encoding)

        return await self._send_with_retry(
            lambda: self._request_once(
                method=cast(HttpMethod, request.method),
                url=request.url,
                headers=request.headers,
                # A BytesIO body gets no Content-Type, only the request's own.
                data=None if request.body is None else BytesIO(request.body),
                quote=False,
                merge_session=False,
                **kwargs,
            )
        )

    async def _send_with_retry(
        self,
        send_once: Callable[[], Awaitable[R]],
        data: Optional[RequestData] = None,
        content: Optional[RequestContent] = None,
    ) -> R:
        body = content if content is not None else data
        body_position = _capture_body_position(data, content)
        strategy = self.retry
        for attempt in range(strategy.count + 1):
            if attempt:
                _rewind_body(body, body_position)
            try:
                return await send_once()
            except RequestException:
                if attempt == strategy.count:
                    raise
                delay = self._retry_delay(attempt + 1)
                if delay:
                    await asyncio.sleep(delay)

    async def head(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="HEAD", url=url, **kwargs)

    async def get(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="GET", url=url, **kwargs)

    async def post(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="POST", url=url, **kwargs)

    async def put(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="PUT", url=url, **kwargs)

    async def patch(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="PATCH", url=url, **kwargs)

    async def delete(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="DELETE", url=url, **kwargs)

    async def options(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="OPTIONS", url=url, **kwargs)

    async def trace(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="TRACE", url=url, **kwargs)

    async def query(self, url: str, **kwargs: Unpack[RequestParams]) -> R:
        return await self.request(method="QUERY", url=url, **kwargs)
