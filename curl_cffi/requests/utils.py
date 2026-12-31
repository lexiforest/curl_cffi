from __future__ import annotations

__all__ = ["HttpVersionLiteral", "set_curl_options", "NOT_SET"]


import ipaddress
import math
import warnings
from collections import Counter
from collections.abc import Callable, Iterable
from io import BytesIO
from json import dumps
from typing import TYPE_CHECKING, Any, Final, Literal, Optional, Union, cast, final
from urllib.parse import ParseResult, parse_qsl, quote, urlencode, urljoin, urlparse

from ..const import CurlFollow, CurlHttpVersion, CurlOpt, CurlSslVersion
from ..curl import DEFAULT_CACERT, DEFAULT_CACERT_NO_ENV, CurlMime
from ..utils import CurlCffiWarning, HttpVersionLiteral
from ..fingerprints import Fingerprint, FingerprintManager, NATIVE_IMPERSONATE_TARGETS
from .cookies import Cookies
from .exceptions import ImpersonateError, InvalidHeader, InvalidURL
from .headers import Headers
from .impersonate import (
    TLS_CIPHER_NAME_MAP,
    TLS_EC_CURVES_MAP,
    TLS_VERSION_MAP,
    ExtraFingerprints,
    resolve_latest_browser_type,
)
from .models import Request
from .streams import RequestContent, RequestData, _FileReader, _IterableReader

if TYPE_CHECKING:
    from ..curl import Curl
    from .cookies import CookieTypes
    from .headers import HeaderTypes
    from .impersonate import BrowserTypeLiteral, ExtraFpDict
    from .session import ProxySpec


HttpMethod = Literal[
    "GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD", "TRACE", "PATCH", "QUERY"
]


SAFE_CHARS = set("!#$%&'()*+,/:;=?@[]~")


# Same rules as requests: names may not start with whitespace, nor contain
# ':' or line breaks; values may not start with whitespace, nor contain line
# breaks. NUL is rejected too, since libcurl strings are NUL-terminated.
# Written with plain string checks instead of regexes: this runs on every
# header of every request.
def _validate_header_line(name: str, value: str) -> None:
    """Reject header names and values that would inject extra header lines."""
    if (
        not name
        or name[0].isspace()
        or ":" in name
        or "\r" in name
        or "\n" in name
        or "\0" in name
    ):
        raise InvalidHeader(
            "Invalid leading whitespace, reserved character(s), or return "
            f"character(s) in header name: {name!r}"
        )
    if value and (
        value[0].isspace() or "\r" in value or "\n" in value or "\0" in value
    ):
        raise InvalidHeader(
            "Invalid leading whitespace, reserved character(s), or return "
            f"character(s) in header value: {value!r}"
        )


def _validate_no_crlf(value: str, what: str) -> None:
    """Reject values written verbatim onto the request line or header block."""
    if "\r" in value or "\n" in value or "\0" in value:
        raise InvalidHeader(f"Invalid return character(s) in {what}: {value!r}")


@final
class NotSetType:
    """
    Unique single initialized type distinct from ``None``.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "NOT_SET"

    def __reduce__(self) -> Literal["NOT_SET"]:
        return "NOT_SET"


NOT_SET: Final[NotSetType] = NotSetType()


# ruff: noqa: SIM116
def normalize_http_version(
    version: Union[CurlHttpVersion, HttpVersionLiteral],
) -> CurlHttpVersion:
    if version == "v1":
        return CurlHttpVersion.V1_1
    elif version == "v3":
        return CurlHttpVersion.V3
    elif version == "v3only":
        return CurlHttpVersion.V3ONLY
    elif version == "v2":
        return CurlHttpVersion.V2_0
    elif version == "v2tls":
        return CurlHttpVersion.V2TLS
    elif version == "v2_prior_knowledge":
        return CurlHttpVersion.V2_PRIOR_KNOWLEDGE

    return version  # type: ignore


def is_absolute_url(url: str) -> bool:
    """Check if the provided url is an absolute url"""
    parsed_url = urlparse(url)
    return bool(parsed_url.scheme and parsed_url.hostname)


def quote_path_and_params(url: str, quote_str: str = ""):
    safe = "".join(SAFE_CHARS - set(quote_str))
    parsed_url = urlparse(url)
    parsed_get_args = parse_qsl(parsed_url.query, keep_blank_values=True)
    encoded_get_args = urlencode(parsed_get_args, doseq=True, safe=safe)
    return ParseResult(
        parsed_url.scheme,
        parsed_url.netloc,
        quote(parsed_url.path, safe=safe),
        parsed_url.params,
        encoded_get_args,
        parsed_url.fragment,
    ).geturl()


def update_url_params(url: str, params: Union[dict, list, tuple]) -> str:
    """Add URL query params to provided URL being aware of existing.

    Args:
        url: string of target URL
        params: dict containing requested params to be added

    Returns:
        string with updated URL

    >> url = 'http://stackoverflow.com/test?answers=true'
    >> new_params = {'answers': False, 'data': ['some','values']}
    >> update_url_params(url, new_params)
    'http://stackoverflow.com/test?data=some&data=values&answers=false'
    """
    # No need to unquote, since requote_uri will be called later.
    parsed_url = urlparse(url)

    # Extracting URL arguments from parsed URL, NOTE the result is a list, not dict
    parsed_get_args = parse_qsl(parsed_url.query, keep_blank_values=True)

    # Merging URL arguments dict with new params
    old_args_counter = Counter(x[0] for x in parsed_get_args)
    if isinstance(params, dict):
        params = list(params.items())
    new_args_counter = Counter(x[0] for x in params)
    for key, value in params:
        # Bool and Dict values should be converted to json-friendly values
        if isinstance(value, bool | dict):
            value = dumps(value)
        # 1 to 1 mapping, we have to search and update it.
        if old_args_counter.get(key) == 1 and new_args_counter.get(key) == 1:
            parsed_get_args = [
                (x if x[0] != key else (key, value)) for x in parsed_get_args
            ]
        else:
            parsed_get_args.append((key, value))

    # Converting URL argument to proper query string
    encoded_get_args = urlencode(parsed_get_args, doseq=True)

    # Creating new parsed result object based on provided with new
    # URL arguments. Same thing happens inside of urlparse.
    new_url = ParseResult(
        parsed_url.scheme,
        parsed_url.netloc,
        parsed_url.path,
        parsed_url.params,
        encoded_get_args,
        parsed_url.fragment,
    ).geturl()

    return new_url


# Adapted from: https://github.com/psf/requests/blob/1ae6fc3137a11e11565ed22436aa1e77277ac98c/src%2Frequests%2Futils.py#L633-L682
# License: Apache 2.0

# The unreserved URI characters (RFC 3986)
UNRESERVED_SET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz" + "0123456789-._~"
)


def unquote_unreserved(uri: str) -> str:
    """Un-escape any percent-escape sequences in a URI that are unreserved
    characters. This leaves all reserved, illegal and non-ASCII bytes encoded.
    """
    parts = uri.split("%")
    for i in range(1, len(parts)):
        h = parts[i][0:2]
        if len(h) == 2 and h.isalnum():
            try:
                c = chr(int(h, 16))
            except ValueError as e:
                raise InvalidURL(f"Invalid percent-escape sequence: '{h}'") from e

            if c in UNRESERVED_SET:
                parts[i] = c + parts[i][2:]
            else:
                parts[i] = f"%{parts[i]}"
        else:
            parts[i] = f"%{parts[i]}"
    return "".join(parts)


def requote_uri(uri: str) -> str:
    """Re-quote the given URI.

    This function passes the given URI through an unquote/quote cycle to
    ensure that it is fully and consistently quoted.
    """
    safe_with_percent = "!#$%&'()*+,/:;=?@[]~|"
    safe_without_percent = "!#$&'()*+,/:;=?@[]~|"
    try:
        # Unquote only the unreserved characters
        # Then quote only illegal characters (do not quote reserved,
        # unreserved, or '%')
        return quote(unquote_unreserved(uri), safe=safe_with_percent)
    except InvalidURL:
        # We couldn't unquote the given URI, so let's try quoting it, but
        # there may be unquoted '%'s in the URI. We need to make sure they're
        # properly quoted so they do not cause issues elsewhere.
        return quote(uri, safe=safe_without_percent)


# TODO: should we move this function to headers.py?
def update_header_line(
    header_lines: list[str], key: str, value: str, replace: bool = False
):
    """Update header line list by key value pair."""
    found = False
    for idx, line in enumerate(header_lines):
        if line.lower().startswith(key.lower() + ":"):
            found = True
            if replace:
                header_lines[idx] = f"{key}: {value}"
            break
    if not found:
        header_lines.append(f"{key}: {value}")


def _header_line_key(header_line: str) -> str:
    """Return the lowercase header key from a curl header line."""
    colon_idx = header_line.find(":")
    semicolon_idx = header_line.find(";")
    indexes = [idx for idx in (colon_idx, semicolon_idx) if idx >= 0]
    if not indexes:
        return header_line.strip().lower()
    return header_line[: min(indexes)].strip().lower()


def set_ja3_options(curl: Curl, ja3: str, permute: bool = False):
    """
    Detailed explanation: https://engineering.salesforce.com/tls-fingerprinting-with-ja3-and-ja3s-247362855967/
    """
    tls_version, ciphers, extensions, curves, curve_formats = ja3.split(",")

    curl_tls_version = TLS_VERSION_MAP[int(tls_version)]
    curl.setopt(CurlOpt.SSLVERSION, curl_tls_version | CurlSslVersion.MAX_DEFAULT)
    assert curl_tls_version == CurlSslVersion.TLSv1_2, "Only TLS v1.2 works for now."

    cipher_names = []
    for cipher in ciphers.split("-"):
        cipher_id = int(cipher)
        cipher_name = TLS_CIPHER_NAME_MAP.get(cipher_id)
        if not cipher_name:
            raise ImpersonateError(f"Cipher {hex(cipher_id)} is not found")
        cipher_names.append(cipher_name)

    curl.setopt(CurlOpt.SSL_CIPHER_LIST, ":".join(cipher_names))

    if extensions.endswith("-21"):
        extensions = extensions[:-3]
        warnings.warn(
            "Padding(21) extension found in ja3 string, whether to add it should "
            "be managed by the SSL engine. The TLS client hello packet may contain "
            "or not contain this extension, any of which should be correct.",
            CurlCffiWarning,
            stacklevel=1,
        )
    if not permute:
        curl.setopt(CurlOpt.TLS_EXTENSION_ORDER, extensions)

    curve_names = []
    for curve in curves.split("-"):
        curve_id = int(curve)
        curve_name = TLS_EC_CURVES_MAP[curve_id]
        curve_names.append(curve_name)

    curl.setopt(CurlOpt.SSL_EC_CURVES, ":".join(curve_names))

    assert int(curve_formats) == 0, "Only curve_formats == 0 is supported."


def set_akamai_options(curl: Curl, akamai: str):
    """
    Detailed explanation: https://www.blackhat.com/docs/eu-17/materials/eu-17-Shuster-Passive-Fingerprinting-Of-HTTP2-Clients-wp.pdf
    """
    settings, window_update, streams, header_order = akamai.split("|")

    # For compatibility with tls.peet.ws
    settings = settings.replace(",", ";")

    curl.setopt(CurlOpt.HTTP_VERSION, CurlHttpVersion.V2_0)

    curl.setopt(CurlOpt.HTTP2_SETTINGS, settings)
    curl.setopt(CurlOpt.HTTP2_WINDOW_UPDATE, int(window_update))

    if streams != "0":
        curl.setopt(CurlOpt.HTTP2_STREAMS, streams)

    # m,a,s,p -> masp
    # curl-impersonate only accepts masp format, without commas.
    curl.setopt(CurlOpt.HTTP2_PSEUDO_HEADERS_ORDER, header_order.replace(",", ""))


def set_perk_options(curl: Curl, perk: str):
    settings, header_order, quic_transport_parameters = perk.split("|")

    curl.setopt(CurlOpt.HTTP3_SETTINGS, settings)

    # m,a,s,p -> masp
    # curl-impersonate only accepts masp format, without commas.
    curl.setopt(CurlOpt.HTTP3_PSEUDO_HEADERS_ORDER, header_order.replace(",", ""))

    curl.setopt(CurlOpt.QUIC_TRANSPORT_PARAMETERS, quic_transport_parameters)


def _set_http3_tls_signature_hashes(curl: Curl, hashes: list[str]) -> None:
    if not isinstance(hashes, list):
        raise TypeError("http3_tls_signature_hashes must be a list of algorithm names")
    curl.setopt(CurlOpt.HTTP3_SIG_HASH_ALGS, ":".join(hashes))


def set_extra_fp(curl: Curl, fp: ExtraFingerprints):
    if fp.tls_signature_algorithms:
        curl.setopt(CurlOpt.SSL_SIG_HASH_ALGS, ",".join(fp.tls_signature_algorithms))

    if fp.tls_min_version is not None:
        curl.setopt(CurlOpt.SSLVERSION, fp.tls_min_version | CurlSslVersion.MAX_DEFAULT)
    if fp.tls_grease is not None:
        curl.setopt(CurlOpt.TLS_GREASE, int(fp.tls_grease))
    if fp.tls_grease_sigalgs is not None:
        curl.setopt(CurlOpt.TLS_GREASE_SIGALGS, int(fp.tls_grease_sigalgs))
    if fp.tls_permute_extensions is not None:
        curl.setopt(CurlOpt.SSL_PERMUTE_EXTENSIONS, int(fp.tls_permute_extensions))
    if fp.tls_cert_compression is not None:
        curl.setopt(CurlOpt.SSL_CERT_COMPRESSION, fp.tls_cert_compression)
    if fp.http2_stream_weight is not None:
        curl.setopt(CurlOpt.STREAM_WEIGHT, fp.http2_stream_weight)
    if fp.http2_stream_exclusive is not None:
        curl.setopt(CurlOpt.STREAM_EXCLUSIVE, fp.http2_stream_exclusive)
    if fp.tls_delegated_credential:
        curl.setopt(CurlOpt.TLS_DELEGATED_CREDENTIALS, fp.tls_delegated_credential)
    if fp.tls_record_size_limit:
        curl.setopt(CurlOpt.TLS_RECORD_SIZE_LIMIT, fp.tls_record_size_limit)
    if fp.http2_no_priority:
        curl.setopt(CurlOpt.HTTP2_NO_PRIORITY, fp.http2_no_priority)
    if fp.header_order:
        curl.setopt(CurlOpt.HTTPHEADER_ORDER, fp.header_order)
    if fp.redirect_header_order:
        curl.setopt(CurlOpt.HTTPHEADER_ORDER_REDIRECTED, fp.redirect_header_order)
    if fp.form_boundary is not None:
        curl.setopt(CurlOpt.FORM_BOUNDARY, fp.form_boundary)
    if fp.split_cookies is not None:
        curl.setopt(CurlOpt.SPLIT_COOKIES, fp.split_cookies)
    if fp.http3_sig_hash_algs is not None:
        if fp.http3_tls_signature_hashes is not None:
            raise TypeError(
                "Cannot specify both http3_tls_signature_hashes and http3_sig_hash_algs"
            )
        warnings.warn(
            "http3_sig_hash_algs is deprecated. Use http3_tls_signature_hashes "
            "with a list of algorithm names instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        curl.setopt(CurlOpt.HTTP3_SIG_HASH_ALGS, fp.http3_sig_hash_algs)
    elif fp.http3_tls_signature_hashes:
        _set_http3_tls_signature_hashes(curl, fp.http3_tls_signature_hashes)
    if fp.http3_tls_extension_order is not None:
        curl.setopt(CurlOpt.HTTP3_TLS_EXTENSION_ORDER, fp.http3_tls_extension_order)
    if fp.quic_initial_packet_number is not None:
        curl.setopt(CurlOpt.QUIC_INITIAL_PACKET_NUMBER, fp.quic_initial_packet_number)


def _normalize_tls_version(version: str) -> CurlSslVersion:
    lookup = {
        "1": CurlSslVersion.TLSv1,
        "1.0": CurlSslVersion.TLSv1_0,
        "1.1": CurlSslVersion.TLSv1_1,
        "1.2": CurlSslVersion.TLSv1_2,
        "1.3": CurlSslVersion.TLSv1_3,
        "tlsv1": CurlSslVersion.TLSv1,
        "tlsv1_0": CurlSslVersion.TLSv1_0,
        "tlsv1_1": CurlSslVersion.TLSv1_1,
        "tlsv1_2": CurlSslVersion.TLSv1_2,
        "tlsv1_3": CurlSslVersion.TLSv1_3,
    }
    key = version.strip().lower()
    if key not in lookup:
        raise ImpersonateError(f"Unsupported TLS version: {version}")
    return lookup[key]


NATIVE_TARGET_NAMES = {item["target_name"] for item in NATIVE_IMPERSONATE_TARGETS}
DEPRECATED_NATIVE_TARGET_ALIASES = {
    "safari15_3",
    "safari15_5",
    "safari17_0",
    "safari17_2_ios",
    "safari18_0",
    "safari18_0_ios",
    "safari18_4",
    "safari18_4_ios",
    "safari26_0",
    "safari26_0_1",
    "safari26_0_ios",
}
# Keep accepting deprecated aliases
NATIVE_TARGET_NAMES.update(DEPRECATED_NATIVE_TARGET_ALIASES)


def _load_named_fingerprint(target: str) -> Optional[Fingerprint]:
    fingerprints = FingerprintManager.load_fingerprints()
    return fingerprints.get(target)


def _is_native_impersonate_target(target: str) -> bool:
    normalized = resolve_latest_browser_type(target)
    return normalized in NATIVE_TARGET_NAMES


def _strip_padding_extension(extension_order: str) -> str:
    return "-".join(part for part in extension_order.split("-") if part != "21")


def _normalize_supported_group(group: str) -> str:
    if group == "X25519Kyber768":
        return "X25519Kyber768Draft00"
    return group


def _apply_fingerprint(
    curl: Curl,
    fingerprint: Fingerprint,
    existing_header_names: set[str],
    default_headers: bool,
) -> None:
    if fingerprint.tls_version:
        tls_version = _normalize_tls_version(fingerprint.tls_version)
        curl.setopt(CurlOpt.SSLVERSION, tls_version | CurlSslVersion.MAX_DEFAULT)

    if fingerprint.tls_ciphers:
        curl.setopt(CurlOpt.SSL_CIPHER_LIST, ":".join(fingerprint.tls_ciphers))

    if fingerprint.tls_extension_order:
        tls_extension_order = _strip_padding_extension(fingerprint.tls_extension_order)
        if not fingerprint.tls_permute_extensions:
            curl.setopt(CurlOpt.TLS_EXTENSION_ORDER, tls_extension_order)

    curl.setopt(CurlOpt.SSL_ENABLE_ALPN, int(fingerprint.tls_alpn))
    curl.setopt(CurlOpt.SSL_ENABLE_ALPS, int(fingerprint.tls_alps))
    curl.setopt(CurlOpt.SSL_ENABLE_TICKET, int(fingerprint.tls_session_ticket))
    curl.setopt(CurlOpt.TLS_GREASE, int(fingerprint.tls_grease))
    if fingerprint.tls_grease_sigalgs is not None:
        curl.setopt(CurlOpt.TLS_GREASE_SIGALGS, int(fingerprint.tls_grease_sigalgs))
    if fingerprint.tls_use_new_alps_codepoint:
        curl.setopt(CurlOpt.SSL_ENABLE_ALPS, 1)
        curl.setopt(
            CurlOpt.TLS_USE_NEW_ALPS_CODEPOINT,
            int(fingerprint.tls_use_new_alps_codepoint),
        )
    # Explicit extension orders are also allowlists in our BoringSSL fork, so
    # enable browser capabilities here and let the selected order suppress them.
    curl.setopt(CurlOpt.TLS_STATUS_REQUEST, 1)
    curl.setopt(
        CurlOpt.TLS_SIGNED_CERT_TIMESTAMPS, int(fingerprint.tls_signed_cert_timestamps)
    )
    curl.setopt(CurlOpt.TLS_KEY_SHARES_LIMIT, fingerprint.tls_key_shares_limit)

    if fingerprint.tls_cert_compression:
        curl.setopt(
            CurlOpt.SSL_CERT_COMPRESSION, ",".join(fingerprint.tls_cert_compression)
        )
    else:
        curl.setopt(CurlOpt.SSL_CERT_COMPRESSION, "")

    if fingerprint.tls_signature_hashes:
        curl.setopt(
            CurlOpt.SSL_SIG_HASH_ALGS, ",".join(fingerprint.tls_signature_hashes)
        )

    if fingerprint.tls_supported_groups:
        normalized_groups = [
            _normalize_supported_group(group)
            for group in fingerprint.tls_supported_groups
        ]
        curl.setopt(CurlOpt.SSL_EC_CURVES, ":".join(normalized_groups))

    if fingerprint.tls_delegated_credentials:
        curl.setopt(
            CurlOpt.TLS_DELEGATED_CREDENTIALS,
            ":".join(fingerprint.tls_delegated_credentials),
        )

    curl.setopt(CurlOpt.SSL_PERMUTE_EXTENSIONS, int(fingerprint.tls_permute_extensions))

    if fingerprint.tls_record_size_limit is not None:
        curl.setopt(CurlOpt.TLS_RECORD_SIZE_LIMIT, fingerprint.tls_record_size_limit)

    if fingerprint.tls_ech is not None:
        curl.setopt(CurlOpt.ECH, fingerprint.tls_ech)

    if fingerprint.tls_trust_anchors is not None:
        curl.setopt(CurlOpt.TLS_TRUST_ANCHORS, ",".join(fingerprint.tls_trust_anchors))

    # http2 settings
    if fingerprint.http2_settings:
        curl.setopt(CurlOpt.HTTP2_SETTINGS, fingerprint.http2_settings)
    if fingerprint.http2_window_update:
        curl.setopt(CurlOpt.HTTP2_WINDOW_UPDATE, int(fingerprint.http2_window_update))
    if fingerprint.http2_streams:
        curl.setopt(CurlOpt.HTTP2_STREAMS, fingerprint.http2_streams)
    if fingerprint.http2_pseudo_headers_order:
        curl.setopt(
            CurlOpt.HTTP2_PSEUDO_HEADERS_ORDER,
            fingerprint.http2_pseudo_headers_order.replace(",", ""),
        )
    if fingerprint.http2_stream_weight is not None:
        curl.setopt(CurlOpt.STREAM_WEIGHT, fingerprint.http2_stream_weight)
    if fingerprint.http2_stream_exclusive is not None:
        curl.setopt(CurlOpt.STREAM_EXCLUSIVE, fingerprint.http2_stream_exclusive)
    if fingerprint.http2_no_priority:
        curl.setopt(CurlOpt.HTTP2_NO_PRIORITY, int(fingerprint.http2_no_priority))

    if fingerprint.header_order:
        curl.setopt(CurlOpt.HTTPHEADER_ORDER, fingerprint.header_order)
    if fingerprint.redirect_header_order:
        curl.setopt(
            CurlOpt.HTTPHEADER_ORDER_REDIRECTED, fingerprint.redirect_header_order
        )
    curl.setopt(CurlOpt.SPLIT_COOKIES, int(fingerprint.split_cookies))
    if fingerprint.form_boundary:
        curl.setopt(CurlOpt.FORM_BOUNDARY, fingerprint.form_boundary)

    # http3 settings
    if fingerprint.http3_settings:
        curl.setopt(CurlOpt.HTTP3_SETTINGS, fingerprint.http3_settings)
    if fingerprint.http3_pseudo_headers_order:
        curl.setopt(
            CurlOpt.HTTP3_PSEUDO_HEADERS_ORDER,
            fingerprint.http3_pseudo_headers_order.replace(",", ""),
        )
    if fingerprint.http3_tls_signature_hashes:
        _set_http3_tls_signature_hashes(curl, fingerprint.http3_tls_signature_hashes)
    if fingerprint.http3_tls_extension_order:
        curl.setopt(
            CurlOpt.HTTP3_TLS_EXTENSION_ORDER, fingerprint.http3_tls_extension_order
        )
    if fingerprint.http3_header_order:
        curl.setopt(CurlOpt.HTTP3_HTTPHEADER_ORDER, fingerprint.http3_header_order)
    if fingerprint.http3_tls_supported_groups:
        normalized_groups = [
            _normalize_supported_group(group)
            for group in fingerprint.http3_tls_supported_groups
        ]
        curl.setopt(CurlOpt.HTTP3_SSL_EC_CURVES, ":".join(normalized_groups))
    if fingerprint.quic_transport_parameters:
        curl.setopt(
            CurlOpt.QUIC_TRANSPORT_PARAMETERS, fingerprint.quic_transport_parameters
        )
    if fingerprint.quic_cid_length is not None:
        curl.setopt(CurlOpt.QUIC_CID_LENGTH, fingerprint.quic_cid_length)
    if fingerprint.quic_initial_packet_number is not None:
        curl.setopt(
            CurlOpt.QUIC_INITIAL_PACKET_NUMBER, fingerprint.quic_initial_packet_number
        )

    # websocket settings
    if fingerprint.ws_header_order:
        curl.setopt(CurlOpt.WS_HTTPHEADER_ORDER, fingerprint.ws_header_order)
    if fingerprint.ws_disable_session_ticket:
        curl.setopt(CurlOpt.WS_SSL_DISABLE_TICKET, 1)
    if fingerprint.ws_tls_cert_compression is not None:
        curl.setopt(
            CurlOpt.WS_SSL_CERT_COMPRESSION,
            ",".join(fingerprint.ws_tls_cert_compression),
        )

    # default headers will not override user-defined headers
    if default_headers and fingerprint.headers:
        header_lines = []
        for key, value in fingerprint.headers.items():
            normalized = key.lower()
            if normalized in existing_header_names:
                continue
            if normalized == "host" and value == "":
                # Empty Host in fingerprints means "use the request host"; adding
                # a custom empty Host line suppresses libcurl's generated Host.
                continue
            existing_header_names.add(normalized)
            header_lines.append(f"{key}: {value}")
        if header_lines:
            curl.setopt(CurlOpt.HTTPHEADER, [h.encode() for h in header_lines])

    if default_headers and fingerprint.http3_headers:
        curl.setopt(
            CurlOpt.HTTP3_HTTPHEADER,
            [
                f"{key}: {value}".encode()
                for key, value in fingerprint.http3_headers.items()
            ],
        )

    if default_headers and fingerprint.ws_headers:
        curl.setopt(
            CurlOpt.WS_HTTPHEADER,
            [
                f"{key}: {value}".encode()
                for key, value in fingerprint.ws_headers.items()
            ],
        )


def set_curl_options(
    curl: Curl,
    method: HttpMethod,
    url: str,
    *,
    params_list: list[
        Union[dict[str, object], list[object], tuple[object, ...], None]
    ] = [],  # noqa: B006
    base_url: Optional[str] = None,
    data: Optional[RequestData] = None,
    content: Optional[RequestContent] = None,
    json: Optional[dict[object, object] | list[object]] = None,
    headers_list: list[Optional[HeaderTypes]] = [],  # noqa: B006
    cookies_list: list[Optional[CookieTypes]] = [],  # noqa: B006
    files: Optional[dict[object, object]] = None,
    auth: Optional[tuple[str, str]] = None,
    timeout: Optional[Union[float, tuple[float, float], object]] = NOT_SET,
    allow_redirects: Optional[Union[bool, CurlFollow, str]] = True,
    max_redirects: Optional[int] = 30,
    proxies_list: list[Optional[ProxySpec]] = [],  # noqa: B006
    proxy: Optional[str] = None,
    proxy_auth: Optional[tuple[str, str]] = None,
    trust_env: bool = True,
    verify_list: list[Union[bool, str, None]] = [],  # noqa: B006
    proxy_verify_list: list[Union[bool, str, None]] = [],  # noqa: B006
    referer: Optional[str] = None,
    accept_encoding: Optional[str] = "gzip, deflate, br, zstd",
    auto_decompress: bool = True,
    content_callback: Optional[Callable[..., object]] = None,
    impersonate: Optional[Union[BrowserTypeLiteral, str, Fingerprint]] = None,
    ja3: Optional[str] = None,
    akamai: Optional[str] = None,
    perk: Optional[str] = None,
    extra_fp: Optional[Union[ExtraFingerprints, ExtraFpDict]] = None,
    default_headers: bool = True,
    quote: Union[str, Literal[False]] = "",
    http_version: Optional[Union[CurlHttpVersion, HttpVersionLiteral]] = None,
    interface: Optional[str] = None,
    dns: Optional[Union[str, list[str]]] = None,
    doh_url: Optional[str] = None,
    cert: Optional[Union[str, tuple[str, str]]] = None,
    stream: Optional[bool] = None,
    max_recv_speed: int = 0,
    multipart: Optional[CurlMime] = None,
    stream_writer: Optional[Callable[[bytes], int]] = None,
    curl_options: Optional[dict[CurlOpt, Any]] = None,
):
    c = curl

    method = method.upper()  # type: ignore
    _validate_no_crlf(method, "method")

    # content/data/body/json
    body_data = content if content is not None else data
    stream_reader: object | None = None
    if content is not None:
        if isinstance(content, str):
            body = content.encode()
        elif isinstance(content, (bytes, bytearray)):
            body = bytes(content)
        elif hasattr(content, "read"):
            stream_reader = _FileReader(content)
            body = b""
        else:
            stream_reader = _IterableReader(cast(Iterable[bytes], content))
            body = b""
    elif isinstance(data, dict | list | tuple):
        body = urlencode(data).encode()
    elif isinstance(data, str):
        body = data.encode()
    elif isinstance(data, BytesIO):
        body = data.read()
    elif isinstance(data, bytes):
        body = data
    elif data is None:
        body = b""
    else:
        raise TypeError("data must be dict/list/tuple, str, BytesIO or bytes")

    if json is not None:
        body = dumps(json, separators=(",", ":")).encode()

    if (
        (content is not None or data is not None or json is not None)
        and multipart is None
        and stream_reader is None
    ):
        request_body = body
    else:
        request_body = None

    # method
    if method == "POST" and stream_reader is None:
        c.setopt(CurlOpt.POST, 1)
    elif method != "GET":
        c.setopt(CurlOpt.CUSTOMREQUEST, method.encode())
    if method == "HEAD":
        c.setopt(CurlOpt.NOBODY, 1)

    # url
    base_params, params = params_list
    if base_params:
        url = update_url_params(url, base_params)
    if params:
        url = update_url_params(url, params)
    if base_url:
        url = urljoin(base_url, url)
    if quote:
        url = quote_path_and_params(url, quote_str=quote)
    if quote is not False:
        url = requote_uri(url)
    c.setopt(CurlOpt.URL, url.encode())

    # Tell libcurl to be aware of bodies and related headers when,
    # 1. POST/PUT/PATCH, even if the body is empty, it's up to curl to decide what to do
    # 2. GET/DELETE with body, although it's against the RFC, some applications.
    #   e.g. Elasticsearch, use this.
    if stream_reader is not None:
        c.setopt(CurlOpt.UPLOAD, 1)
        c.setopt(CurlOpt.READDATA, stream_reader)
        if isinstance(stream_reader, _FileReader) and stream_reader.rewindable:
            c.setopt(CurlOpt.SEEKDATA, stream_reader)
        c.setopt(CurlOpt.CUSTOMREQUEST, method.encode())
    elif body or method in ("POST", "PUT", "PATCH"):
        c.setopt(CurlOpt.POSTFIELDS, body)
        # necessary if body contains '\0'
        c.setopt(CurlOpt.POSTFIELDSIZE, len(body))
        if method == "GET":
            c.setopt(CurlOpt.CUSTOMREQUEST, method)

    # headers
    base_headers, headers = headers_list

    # let headers encoding take precedence over base headers encoding
    encoding = headers.encoding if isinstance(headers, Headers) else None
    h = Headers(base_headers, encoding=encoding)
    h.update(headers)
    for name, value in h.multi_items():
        # None means "drop this header", which writes no value at all
        _validate_header_line(name, value or "")

    # set the uploading size if it's known
    if stream_reader is not None:
        if isinstance(stream_reader, _FileReader) and stream_reader.length is not None:
            content_length = str(stream_reader.length)
            h["Content-Length"] = content_length
        else:
            content_length = h.get("content-length")
        if content_length is not None:
            c.setopt(CurlOpt.INFILESIZE_LARGE, int(content_length))

    # Previously we removed Host for https://github.com/lexiforest/curl_cffi/issues/119
    # Since curl-impersonate 1.5.0, curl always use Host parsed from url as cookiehost

    # Make curl always include empty headers.
    # See: https://stackoverflow.com/a/32911474/1061155
    header_lines = []
    for k, v in h.multi_items():
        if v is None:
            header_lines.append(f"{k}:")  # Explictly disable this header
        elif v == "":
            header_lines.append(f"{k};")  # Add an empty valued header
        else:
            header_lines.append(f"{k}: {v}")

    # Add content-type if missing
    if json is not None:
        update_header_line(header_lines, "Content-Type", "application/json")
    if content is None and isinstance(data, dict) and method != "POST":
        update_header_line(
            header_lines, "Content-Type", "application/x-www-form-urlencoded"
        )
    if isinstance(body_data, (str, bytes, bytearray)) and body_data:
        update_header_line(header_lines, "Content-Type", "application/octet-stream")

    # Never send `Expect` header.
    update_header_line(header_lines, "Expect", "", replace=True)

    c.setopt(CurlOpt.HTTPHEADER, [h.encode() for h in header_lines])

    # Collect user defined headers if default_headers are to be used.
    if default_headers:
        existing_header_names = {_header_line_key(line) for line in header_lines}
    else:
        existing_header_names = set()

    req = Request(url, h, method, request_body)

    # cookies
    c.setopt(CurlOpt.COOKIEFILE, b"")  # always enable the curl cookie engine first
    c.setopt(CurlOpt.COOKIELIST, "ALL")  # remove all the old cookies first.

    base_cookies, cookies = cookies_list

    if base_cookies:
        for morsel in base_cookies.get_cookies_for_curl(req):  # type: ignore
            curl.setopt(CurlOpt.COOKIELIST, morsel.to_curl_format())
    if cookies:
        temp_cookies = Cookies(cookies)
        for morsel in temp_cookies.get_cookies_for_curl(req):
            curl.setopt(CurlOpt.COOKIELIST, morsel.to_curl_format())

    # files
    if files:
        raise NotImplementedError(
            "files is not supported, use `multipart`. See examples here: "
            "https://github.com/lexiforest/curl_cffi/blob/main/examples/upload.py"
        )

    # multipart
    if multipart:
        # multipart will overrides postfields
        for k, v in cast(dict, data or {}).items():
            multipart.addpart(name=k, data=v.encode() if isinstance(v, str) else v)
        c.setopt(CurlOpt.MIMEPOST, multipart._form)

    # auth
    if auth:
        username, password = auth
        c.setopt(CurlOpt.USERNAME, username.encode())  # pyright: ignore [reportPossiblyUnboundVariable=none]
        c.setopt(CurlOpt.PASSWORD, password.encode())  # pyright: ignore [reportPossiblyUnboundVariable=none]

    # timeout
    if timeout is None:
        timeout = 0  # indefinitely

    if isinstance(timeout, tuple):
        connect_timeout, read_timeout = timeout
        all_timeout = connect_timeout + read_timeout
        c.setopt(CurlOpt.CONNECTTIMEOUT_MS, int(connect_timeout * 1000))
        if not stream:
            c.setopt(CurlOpt.TIMEOUT_MS, int(all_timeout * 1000))
        else:
            # trick from: https://github.com/lexiforest/curl_cffi/issues/156
            c.setopt(CurlOpt.LOW_SPEED_LIMIT, 1)
            c.setopt(CurlOpt.LOW_SPEED_TIME, math.ceil(all_timeout))

    elif isinstance(timeout, int | float):
        if not stream:
            c.setopt(CurlOpt.TIMEOUT_MS, int(timeout * 1000))
        else:
            c.setopt(CurlOpt.CONNECTTIMEOUT_MS, int(timeout * 1000))
            c.setopt(CurlOpt.LOW_SPEED_LIMIT, 1)
            c.setopt(CurlOpt.LOW_SPEED_TIME, math.ceil(timeout))

    # allow_redirects
    if isinstance(allow_redirects, CurlFollow):
        c.setopt(CurlOpt.FOLLOWLOCATION, int(allow_redirects))
    elif allow_redirects == "safe":
        c.setopt(CurlOpt.FOLLOWLOCATION, int(CurlFollow.SAFE))
    else:
        c.setopt(CurlOpt.FOLLOWLOCATION, int(allow_redirects))  # type: ignore

    # max_redirects
    c.setopt(CurlOpt.MAXREDIRS, max_redirects)

    # proxies
    base_proxies, proxies = proxies_list
    if proxy and proxies:
        raise TypeError("Cannot specify both 'proxy' and 'proxies'")
    if proxy:
        proxies = {"all": proxy}
    if proxies is None:
        proxies = base_proxies

    proxy_set = False
    if proxies:
        # Turn on proxy_credential_no_reuse, which has the following benefits:
        # 1. New connection will be made when proxy username changed
        # 2. New TLS session will be created based on proxy address, i.e. when accessing
        #    the same site with different proxies, TLS session won't leak previous IP.
        c.setopt(CurlOpt.PROXY_CREDENTIAL_NO_REUSE, 1)

        parts = urlparse(url)
        proxy = cast(Optional[str], proxies.get(parts.scheme, proxies.get("all")))
        if parts.hostname:
            proxy = (
                proxies.get(  # type: ignore
                    f"{parts.scheme}://{parts.hostname}",
                    proxies.get(f"all://{parts.hostname}"),
                )
                or proxy
            )

        if proxy is not None:
            c.setopt(CurlOpt.PROXY, proxy)
            proxy_set = True

            if parts.scheme == "https":
                if proxy.startswith("https://"):
                    warnings.warn(
                        "Make sure you are using https over https proxy, otherwise, "
                        "the proxy prefix should be 'http://' not 'https://', "
                        "see: https://github.com/lexiforest/curl_cffi/issues/6",
                        CurlCffiWarning,
                        stacklevel=2,
                    )
                # For https site with http tunnel proxy, tell curl to enable tunneling
                if not proxy.startswith("socks"):
                    c.setopt(CurlOpt.HTTPPROXYTUNNEL, 1)

            # proxy_auth
            if proxy_auth:
                username, password = proxy_auth
                c.setopt(CurlOpt.PROXYUSERNAME, username.encode())
                c.setopt(CurlOpt.PROXYPASSWORD, password.encode())

    # libcurl reads http_proxy, https_proxy, all_proxy and no_proxy on its own.
    # An empty PROXY turns off the environment proxy, and an empty NOPROXY stops
    # no_proxy from bypassing a proxy that was passed in explicitly.
    if not trust_env:
        if not proxy_set:
            c.setopt(CurlOpt.PROXY, "")
        c.setopt(CurlOpt.NOPROXY, "")

    # The handle's default CA may come from the environment. Keep a custom
    # handle CA, and use the fallback independently for each TLS connection.
    fallback_ca = None
    if not trust_env:
        fallback_ca = c._cacert
        if fallback_ca == DEFAULT_CACERT:
            fallback_ca = DEFAULT_CACERT_NO_ENV

    # verify
    base_verify, verify = verify_list
    disable_verify = verify is False or not base_verify and verify is None
    c._skip_cacert = disable_verify  # type: ignore
    if disable_verify:
        c.setopt(CurlOpt.SSL_VERIFYPEER, 0)
        c.setopt(CurlOpt.SSL_VERIFYHOST, 0)

    # cert for this single request
    if isinstance(verify, str):
        c.setopt(CurlOpt.CAINFO, verify)

    # cert for the session
    elif verify in (None, True) and isinstance(base_verify, str):
        c.setopt(CurlOpt.CAINFO, base_verify)
    elif not disable_verify and fallback_ca is not None:
        c.setopt(CurlOpt.CAINFO, fallback_ca)

    # proxy verify, kept separate from the destination trust above: a CA that is
    # trusted to authenticate the proxy must not be able to authenticate the
    # destination, or a compromised HTTPS proxy could forge any destination.
    base_proxy_verify, proxy_verify = proxy_verify_list or (None, None)
    if proxy_verify is False or (proxy_verify is None and base_proxy_verify is False):
        c.setopt(CurlOpt.PROXY_SSL_VERIFYPEER, 0)
        c.setopt(CurlOpt.PROXY_SSL_VERIFYHOST, 0)
    elif isinstance(proxy_verify, str):
        c.setopt(CurlOpt.PROXY_CAINFO, proxy_verify)
    elif proxy_verify in (None, True) and isinstance(base_proxy_verify, str):
        c.setopt(CurlOpt.PROXY_CAINFO, base_proxy_verify)
    elif fallback_ca is not None:
        c.setopt(CurlOpt.PROXY_CAINFO, fallback_ca)

    # referer
    if referer:
        _validate_no_crlf(referer, "referer")
        c.setopt(CurlOpt.REFERER, referer.encode())

    # accept_encoding
    if accept_encoding is not None:
        c.setopt(CurlOpt.ACCEPT_ENCODING, accept_encoding.encode())

    # cert
    if cert:
        if isinstance(cert, str):
            c.setopt(CurlOpt.SSLCERT, cert)
        else:
            cert, key = cert
            c.setopt(CurlOpt.SSLCERT, cert)
            c.setopt(CurlOpt.SSLKEY, key)

    # http_version, before impersonation, which relies on checking if user wants http/3
    if http_version:
        http_version = normalize_http_version(http_version)
        c.setopt(CurlOpt.HTTP_VERSION, http_version)

    # impersonate
    if impersonate:
        if isinstance(impersonate, Fingerprint):
            _apply_fingerprint(c, impersonate, existing_header_names, default_headers)
        else:
            if _is_native_impersonate_target(impersonate):
                normalized = resolve_latest_browser_type(impersonate)
                ret = c.impersonate(normalized, default_headers=default_headers)  # type: ignore
                if ret != 0:
                    raise ImpersonateError(
                        f"Impersonating {normalized} is not supported"
                    )
            else:
                fingerprint = _load_named_fingerprint(impersonate)
                if fingerprint is None:
                    raise ImpersonateError(
                        f"Impersonating {impersonate} is not supported"
                    )
                _apply_fingerprint(
                    c, fingerprint, existing_header_names, default_headers
                )

    # ja3 string
    if ja3:
        if impersonate is not None:
            warnings.warn(
                "JA3 fingerprint was altered after impersonated version was set.",
                CurlCffiWarning,
                stacklevel=1,
            )
        permute = False
        if isinstance(extra_fp, ExtraFingerprints) and extra_fp.tls_permute_extensions:
            permute = True
        if isinstance(extra_fp, dict) and extra_fp.get("tls_permute_extensions"):
            permute = True
        set_ja3_options(c, ja3, permute=permute)

    # extra_fp options
    if extra_fp:
        if isinstance(extra_fp, dict):
            extra_fp = ExtraFingerprints(**extra_fp)
        if impersonate is not None:
            warnings.warn(
                "Extra fingerprints were altered after impersonated version was set.",
                CurlCffiWarning,
                stacklevel=1,
            )
        set_extra_fp(c, extra_fp)

    # akamai string
    if akamai:
        if impersonate is not None:
            warnings.warn(
                "Akamai fingerprint was altered after impersonated version was set.",
                CurlCffiWarning,
                stacklevel=1,
            )
        set_akamai_options(c, akamai)

    # perk string
    if perk:
        if impersonate is not None:
            warnings.warn(
                "Perk fingerprint was altered after impersonated version was set.",
                CurlCffiWarning,
                stacklevel=1,
            )
        set_perk_options(c, perk)

    buffer = None
    if stream_writer is not None:
        c.setopt(CurlOpt.WRITEFUNCTION, stream_writer)
    elif content_callback is not None:
        c.setopt(CurlOpt.WRITEFUNCTION, content_callback)
    else:
        buffer = BytesIO()
        c.setopt(CurlOpt.WRITEDATA, buffer)
    header_buffer = BytesIO()
    c.setopt(CurlOpt.HEADERDATA, header_buffer)

    # interface
    if interface:
        value = interface
        if "!" not in interface:
            try:
                ipaddress.ip_address(interface)
            except ValueError:
                pass
            else:
                value = f"host!{interface}"
        c.setopt(CurlOpt.INTERFACE, value.encode())

    if dns:
        servers = dns if isinstance(dns, str) else ",".join(dns)
        c.setopt(CurlOpt.DNS_SERVERS, servers.encode())

    if doh_url:
        c.setopt(CurlOpt.DOH_URL, doh_url.encode())

    # max_recv_speed
    # do not check, since 0 is a valid value to disable it
    c.setopt(CurlOpt.MAX_RECV_SPEED_LARGE, max_recv_speed)

    # set extra options, after all others, because it will alter some options
    if curl_options:
        for option, setting in curl_options.items():
            c.setopt(option, setting)

    if not auto_decompress:
        # Preserve Accept-Encoding and transfer decoding (e.g. chunk framing).
        c.setopt(CurlOpt.HTTP_CONTENT_DECODING, 0)

    return req, buffer, header_buffer
