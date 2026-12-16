import base64
import gc
import json
import os
import weakref
from importlib import import_module
from io import BytesIO
from typing import cast
from unittest.mock import patch

import pytest
import trustme

from curl_cffi import (
    Curl,
    CurlECode,
    CurlError,
    CurlInfo,
    CurlOpt,
    CurlProxyType,
    _wrapper,
    ffi,
)
from curl_cffi.curl import _default_cacert

#######################################################################################
# testing setopt
#######################################################################################


def test_get(server):
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())
    c.perform()


def test_post(server):
    c = Curl()
    url = str(server.url.copy_with(path="/echo_body"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.POST, 1)
    c.setopt(CurlOpt.POSTFIELDS, b"foo=bar")
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    assert buffer.getvalue() == b"foo=bar"


def test_put(server):
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())
    c.setopt(CurlOpt.CUSTOMREQUEST, b"PUT")
    c.perform()


def test_delete(server):
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())
    c.setopt(CurlOpt.CUSTOMREQUEST, b"DELETE")
    c.perform()


def test_post_data_with_size(server):
    c = Curl()
    url = str(server.url.copy_with(path="/echo_body"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.CUSTOMREQUEST, b"POST")
    c.setopt(CurlOpt.POSTFIELDS, b"\0" * 7)
    c.setopt(CurlOpt.POSTFIELDSIZE, 7)
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    assert buffer.getvalue() == b"\0" * 7


def test_headers(server):
    c = Curl()
    url = str(server.url.copy_with(path="/echo_headers"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.HTTPHEADER, [b"Foo: bar"])
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    headers = json.loads(buffer.getvalue().decode())
    assert headers["Foo"][0] == "bar"

    # https://github.com/lexiforest/curl_cffi/issues/16
    c.setopt(CurlOpt.HTTPHEADER, [b"Foo: baz"])
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    headers = json.loads(buffer.getvalue().decode())
    assert headers["Foo"][0] == "baz"


def test_protocol_specific_header_lists():
    c = Curl()
    try:
        c.setopt(CurlOpt.HTTP3_HTTPHEADER, [b"X-H3: yes"])
        c.setopt(CurlOpt.WS_HTTPHEADER, [b"X-WS: yes"])

        assert _wrapper.ffi.string(c._http3_headers.data) == b"X-H3: yes"
        assert _wrapper.ffi.string(c._ws_headers.data) == b"X-WS: yes"

        c.clean_handles_and_buffers()

        assert c._http3_headers == _wrapper.ffi.NULL
        assert c._ws_headers == _wrapper.ffi.NULL
    finally:
        c.close()


def test_proxy_headers(server):
    # XXX: only tests that proxy header is not present for target server, should add
    # tests that verifies proxy headers are sent to proxy server.
    c = Curl()
    url = str(server.url.copy_with(path="/echo_headers"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.PROXYHEADER, [b"Foo: bar"])
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    headers = json.loads(buffer.getvalue().decode())
    assert "Foo" not in headers

    # https://github.com/lexiforest/curl_cffi/issues/16
    c.setopt(CurlOpt.PROXYHEADER, [b"Foo: baz"])
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    headers = json.loads(buffer.getvalue().decode())
    assert "Foo" not in headers


def test_http3_proxy_type():
    c = Curl()
    c.setopt(CurlOpt.PROXYTYPE, CurlProxyType.HTTPS3)


def test_write_function_memory_leak(server):
    c = Curl()
    for _ in range(10):
        url = str(server.url.copy_with(path="/echo_headers"))
        c.setopt(CurlOpt.URL, url.encode())
        c.setopt(CurlOpt.HTTPHEADER, [b"Foo: bar"])
        buffer = BytesIO()
        c.setopt(CurlOpt.WRITEDATA, buffer)
        c.perform()
    assert c._write_handle is None


def test_reset_cleans_wrapper_resources():
    c = Curl()
    try:
        c.setopt(CurlOpt.HTTPHEADER, [b"Foo: bar"])
        c.setopt(CurlOpt.PROXYHEADER, [b"Proxy-Foo: bar"])
        c.setopt(CurlOpt.RESOLVE, ["example.com:443:127.0.0.1"])
        c.setopt(CurlOpt.WRITEDATA, BytesIO())

        assert c._headers != _wrapper.ffi.NULL
        assert c._proxy_headers != _wrapper.ffi.NULL
        assert c._resolve != _wrapper.ffi.NULL
        assert c._write_handle is not None

        c.reset()

        assert c._headers == _wrapper.ffi.NULL
        assert c._proxy_headers == _wrapper.ffi.NULL
        assert c._resolve == _wrapper.ffi.NULL
        assert c._write_handle is None
    finally:
        c.close()


def test_write_function(server):
    c = Curl()
    url = str(server.url.copy_with(path="/echo_body"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.POST, 1)
    c.setopt(CurlOpt.POSTFIELDS, b"foo=bar")

    buffer = BytesIO()

    def write(data: bytes):
        buffer.write(data)
        return len(data)

    c.setopt(CurlOpt.WRITEFUNCTION, write)
    c.perform()
    assert buffer.getvalue() == b"foo=bar"


def test_write_function_keyboard_interrupt(server):
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())

    def write(data: bytes):
        raise KeyboardInterrupt

    c.setopt(CurlOpt.WRITEFUNCTION, write)
    with pytest.raises(KeyboardInterrupt):
        c.perform()


def test_debug_function_exception(server):
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())
    c.setopt(CurlOpt.WRITEDATA, BytesIO())
    c.setopt(CurlOpt.VERBOSE, 1)

    def debug(type_: int, data: bytes):
        raise ValueError("debug callback failed")

    c.setopt(CurlOpt.DEBUGFUNCTION, debug)
    with pytest.raises(ValueError, match="debug callback failed"):
        c.perform()


def test_read_function(server):
    c = Curl()
    url = str(server.url.copy_with(path="/echo_body"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.UPLOAD, 1)
    data = b"hello world"
    source = BytesIO(data)

    def read(max_len: int) -> bytes:
        return source.read(max_len)

    c.setopt(CurlOpt.READFUNCTION, read)
    c.setopt(CurlOpt.INFILESIZE, len(data))

    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    assert buffer.getvalue() == data


def test_cookies(server):
    c = Curl()
    url = str(server.url.copy_with(path="/echo_cookies"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.COOKIE, b"foo=bar")
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    cookies = json.loads(buffer.getvalue().decode())
    # print(cookies)
    assert cookies["foo"] == "bar"


def test_auth(server):
    c = Curl()
    url = str(server.url.copy_with(path="/echo_headers"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.USERNAME, b"foo")
    c.setopt(CurlOpt.PASSWORD, b"bar")
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    headers = json.loads(buffer.getvalue().decode())
    assert (
        headers["Authorization"][0] == f"Basic {base64.b64encode(b'foo:bar').decode()}"
    )


def test_timeout(server):
    c = Curl()
    url = str(server.url.copy_with(path="/slow_response"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.TIMEOUT_MS, 100)
    with pytest.raises(CurlError, match=r"curl: \(28\)"):
        c.perform()


def test_repeated_headers_after_error(server):
    c = Curl()
    url = str(server.url.copy_with(path="/slow_response"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.TIMEOUT_MS, 100)
    c.setopt(CurlOpt.HTTPHEADER, [b"Foo: bar"])
    with pytest.raises(CurlError, match=r"curl: \(28\)"):
        c.perform()

    # another request
    url = str(server.url.copy_with(path="/echo_headers"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.TIMEOUT_MS, 0)
    c.setopt(CurlOpt.HTTPHEADER, [b"Foo: bar"])
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    headers = json.loads(buffer.getvalue().decode())
    assert len(headers["Foo"]) == 1
    # print(headers)


def test_follow_redirect(server):
    c = Curl()
    url = str(server.url.copy_with(path="/redirect_301"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.FOLLOWLOCATION, 1)
    c.perform()
    assert c.getinfo(CurlInfo.RESPONSE_CODE) == 200
    assert c.getinfo(CurlInfo.REDIRECT_HISTORY) == [f"301\t{url}".encode()]


def test_not_follow_redirect(server):
    c = Curl()
    url = str(server.url.copy_with(path="/redirect_301"))
    c.setopt(CurlOpt.URL, url.encode())
    c.perform()
    assert c.getinfo(CurlInfo.RESPONSE_CODE) == 301
    assert c.getinfo(CurlInfo.REDIRECT_HISTORY) == []


def test_http_proxy_changed_path(server):
    c = Curl()
    proxy_url = str(server.url).rstrip("/")
    print("proxy url", proxy_url)
    c.setopt(CurlOpt.URL, b"http://example.org")
    c.setopt(CurlOpt.PROXY, proxy_url.encode())
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    rsp = json.loads(buffer.getvalue().decode())
    assert rsp["Hello"] == "http_proxy!"


def test_https_proxy_using_connect(server):
    c = Curl()
    proxy_url = str(server.url)
    c.setopt(CurlOpt.URL, b"https://example.org")
    c.setopt(CurlOpt.PROXY, proxy_url.encode())
    c.setopt(CurlOpt.HTTPPROXYTUNNEL, 1)
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    with pytest.raises(CurlError, match=r"curl: \(35\)"):
        c.perform()


def test_verify(https_server):
    c = Curl()
    url = str(https_server.url)
    c.setopt(CurlOpt.URL, url.encode())
    with pytest.raises(CurlError) as exc_info:
        c.perform()
    assert exc_info.value.code == CurlECode.PEER_FAILED_VERIFICATION


def test_verify_false(https_server):
    c = Curl()
    url = str(https_server.url)
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.SSL_VERIFYPEER, 0)
    c.setopt(CurlOpt.SSL_VERIFYHOST, 0)
    c.perform()


def test_cainfo_blob(https_server, cert_authority):
    c = Curl()
    url = https_server.url.copy_with(host="localhost")
    c.setopt(CurlOpt.URL, str(url).encode())
    c.setopt(CurlOpt.CAINFO_BLOB, cert_authority.cert_pem.bytes())
    c.setopt(CurlOpt.WRITEDATA, BytesIO())
    c.perform()
    assert c.getinfo(CurlInfo.RESPONSE_CODE) == 200


def test_cainfo_blob_untrusted(https_server):
    c = Curl()
    c.setopt(CurlOpt.URL, str(https_server.url).encode())
    c.setopt(CurlOpt.CAINFO_BLOB, trustme.CA().cert_pem.bytes())
    with pytest.raises(CurlError) as exc_info:
        c.perform()
    assert exc_info.value.code == CurlECode.PEER_FAILED_VERIFICATION


@pytest.mark.parametrize("value", [None, ffi.NULL], ids=["none", "ffi_null"])
def test_cainfo_blob_clear(https_server, ca_cert_pem_file, value):
    c = Curl()
    try:
        url = https_server.url.copy_with(host="localhost")
        c.setopt(CurlOpt.URL, str(url).encode())
        c.setopt(CurlOpt.CAINFO, ca_cert_pem_file)
        c.setopt(CurlOpt.CAINFO_BLOB, trustme.CA().cert_pem.bytes())
        with pytest.raises(CurlError) as exc_info:
            c.perform()
        assert exc_info.value.code == CurlECode.PEER_FAILED_VERIFICATION

        c.setopt(CurlOpt.CAINFO_BLOB, value)
        c.setopt(CurlOpt.WRITEDATA, BytesIO())
        c.perform()
        assert c.getinfo(CurlInfo.RESPONSE_CODE) == 200
    finally:
        c.close()


def test_sslcert_blob(mtls_server, cert_authority, client_cert):
    c = Curl()
    url = mtls_server.url.copy_with(host="localhost")
    c.setopt(CurlOpt.URL, str(url).encode())
    c.setopt(CurlOpt.CAINFO_BLOB, cert_authority.cert_pem.bytes())
    # bytearray and str are accepted as well as bytes
    c.setopt(CurlOpt.SSLCERT_BLOB, bytearray(client_cert.cert_chain_pems[0].bytes()))
    c.setopt(CurlOpt.SSLCERTTYPE, "PEM")
    c.setopt(CurlOpt.SSLKEY_BLOB, client_cert.private_key_pem.bytes().decode())
    c.setopt(CurlOpt.SSLKEYTYPE, "PEM")
    c.setopt(CurlOpt.WRITEDATA, BytesIO())
    c.perform()
    assert c.getinfo(CurlInfo.RESPONSE_CODE) == 200


def test_sslcert_blob_missing(mtls_server, cert_authority):
    c = Curl()
    url = mtls_server.url.copy_with(host="localhost")
    c.setopt(CurlOpt.URL, str(url).encode())
    c.setopt(CurlOpt.CAINFO_BLOB, cert_authority.cert_pem.bytes())
    with pytest.raises(CurlError):
        c.perform()


def test_referer(server):
    c = Curl()
    url = str(server.url.copy_with(path="/echo_headers"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.REFERER, b"http://example.org")
    buffer = BytesIO()
    c.setopt(CurlOpt.WRITEDATA, buffer)
    c.perform()
    headers = json.loads(buffer.getvalue().decode())
    assert headers["Referer"][0] == "http://example.org"


#######################################################################################
# testing getinfo
#######################################################################################


def test_effective_url(server):
    c = Curl()
    url = str(server.url.copy_with(path="/redirect_301"))
    c.setopt(CurlOpt.URL, url.encode())
    c.setopt(CurlOpt.FOLLOWLOCATION, 1)
    c.perform()
    assert c.getinfo(CurlInfo.EFFECTIVE_URL) == str(server.url).encode()


def test_status_code(server):
    c = Curl()
    url = str(server.url)
    c.setopt(CurlOpt.URL, url.encode())
    c.perform()
    assert c.getinfo(CurlInfo.RESPONSE_CODE) == 200


def test_active_socket(server):
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())
    c.setopt(CurlOpt.CONNECT_ONLY, 1)
    c.perform()
    socket = c.getinfo(CurlInfo.ACTIVESOCKET)
    assert isinstance(socket, int)
    assert socket >= 0


def test_active_socket_without_connection():
    c = Curl()
    assert c.getinfo(CurlInfo.ACTIVESOCKET) == -1


def test_response_headers(server):
    c = Curl()
    url = str(server.url.copy_with(path="/set_headers"))
    c.setopt(CurlOpt.URL, url.encode())
    buffer = BytesIO()
    c.setopt(CurlOpt.HEADERDATA, buffer)
    c.perform()
    headers = buffer.getvalue().decode()
    for line in headers.splitlines():
        if line.startswith("x-test"):
            assert line.startswith("x-test: test")


def test_response_cookies(server):
    c = Curl()
    url = str(server.url.copy_with(path="/set_cookies"))
    c.setopt(CurlOpt.URL, url.encode())
    buffer = BytesIO()
    c.setopt(CurlOpt.HEADERDATA, buffer)
    c.perform()
    headers = buffer.getvalue()
    cookie = c.parse_cookie_headers(headers.splitlines())
    for name, morsel in cookie.items():
        if name == "foo":
            assert morsel.value == "bar"


def test_elapsed(server):
    c = Curl()
    url = str(server.url)
    c.setopt(CurlOpt.URL, url.encode())
    c.perform()
    assert cast(int, c.getinfo(CurlInfo.TOTAL_TIME)) > 0


def test_reason(server):
    c = Curl()
    url = str(server.url)
    c.setopt(CurlOpt.URL, url.encode())
    buffer = BytesIO()
    c.setopt(CurlOpt.HEADERDATA, buffer)
    c.perform()
    headers = buffer.getvalue()
    headers = headers.splitlines()
    assert c.get_reason_phrase(headers[0]) == b"OK"


def test_resolve(server):
    c = Curl()
    url = "http://example.com:8008"
    c.setopt(CurlOpt.RESOLVE, ["example.com:8008:127.0.0.1"])
    c.setopt(CurlOpt.URL, url)
    c.perform()


def test_duphandle(server):
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url.copy_with(path="/redirect_loop")).encode())
    c.setopt(CurlOpt.FOLLOWLOCATION, 1)
    c.setopt(CurlOpt.MAXREDIRS, 2)
    c = c.duphandle()
    with pytest.raises(CurlError):
        c.perform()


def test_resolve_curl_version_does_not_need_easy_handle(monkeypatch):
    version_module = import_module("curl_cffi.__version__")

    class DummyFFI:
        @staticmethod
        def string(value):
            return value

    class DummyLib:
        @staticmethod
        def curl_version():
            return b"libcurl/fake"

        @staticmethod
        def curl_easy_init():
            raise AssertionError("curl_easy_init should not be called")

    monkeypatch.setattr(_wrapper, "ffi", DummyFFI())
    monkeypatch.setattr(_wrapper, "lib", DummyLib())

    assert version_module._resolve_curl_version() == "libcurl/fake"


# ---------------------------------------------------------------------------
# _default_cacert tests
# ---------------------------------------------------------------------------


def test_default_cacert_ssl_cert_file(tmp_path):
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("dummy")
    with patch.dict(os.environ, {"SSL_CERT_FILE": str(ca_file)}, clear=False):
        assert _default_cacert() == str(ca_file)


def test_default_cacert_curl_ca_bundle(tmp_path):
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("dummy")
    env = {"CURL_CA_BUNDLE": str(ca_file)}
    with patch.dict(os.environ, env, clear=False):
        # Remove SSL_CERT_FILE to avoid it taking priority
        os.environ.pop("SSL_CERT_FILE", None)
        assert _default_cacert() == str(ca_file)


def test_default_cacert_env_priority(tmp_path):
    ssl_file = tmp_path / "ssl.pem"
    ssl_file.write_text("dummy")
    curl_file = tmp_path / "curl.pem"
    curl_file.write_text("dummy")
    env = {"SSL_CERT_FILE": str(ssl_file), "CURL_CA_BUNDLE": str(curl_file)}
    with patch.dict(os.environ, env, clear=False):
        assert _default_cacert() == str(ssl_file)


def test_default_cacert_env_nonexistent_path_skipped(tmp_path):
    env = {"SSL_CERT_FILE": "/nonexistent/ca.pem"}
    with patch.dict(os.environ, env, clear=False):
        # Should not return the nonexistent path
        result = _default_cacert()
        assert result != "/nonexistent/ca.pem"


def test_default_cacert_falls_back_without_env():
    env_clear = {"SSL_CERT_FILE": "", "CURL_CA_BUNDLE": "", "REQUESTS_CA_BUNDLE": ""}
    with patch.dict(os.environ, env_clear, clear=False):
        result = _default_cacert()
        # Should return either the system CA or certifi
        assert os.path.exists(result)


def test_default_cacert_without_trust_env(tmp_path):
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("dummy")
    env = {
        "SSL_CERT_FILE": str(ca_file),
        "CURL_CA_BUNDLE": str(ca_file),
        "REQUESTS_CA_BUNDLE": str(ca_file),
    }
    with patch.dict(os.environ, env, clear=False):
        result = _default_cacert(trust_env=False)
        assert result != str(ca_file)
        assert os.path.exists(result)


def test_error_falls_back_to_the_code_text_when_the_buffer_is_empty():
    c = Curl()

    error = c._get_error(CurlECode.HTTP2, "perform")

    assert error.code == CurlECode.HTTP2
    assert str(error).startswith(
        "Failed to perform, curl: (16) Error in the HTTP2 framing layer. "
    )


def test_error_keeps_the_buffer_text_when_libcurl_sets_it():
    c = Curl()
    _wrapper.ffi.memmove(c._error_buffer, b"custom detail", 13)

    error = c._get_error(CurlECode.HTTP2, "perform")

    assert "curl: (16) custom detail. " in str(error)


def test_error_is_freed_without_gc():
    c = Curl()
    gc.disable()
    try:
        try:
            c._check_error(CurlECode.AGAIN, "WS_RECV")
        except CurlError as e:
            ref = weakref.ref(e)
        assert ref() is None
    finally:
        gc.enable()
