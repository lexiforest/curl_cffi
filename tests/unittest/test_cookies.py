import pickle
import socket
import threading
from http.cookiejar import Cookie, CookieJar
from types import SimpleNamespace

import pytest

from curl_cffi.requests import Session
from curl_cffi.requests.cookies import Cookies, CurlMorsel
from curl_cffi.requests.errors import CookieConflict, RequestsError


def test_cookies_conflict():
    c = Cookies()
    c.set("foo", "bar", domain="example.com")
    c.set("foo", "baz", domain="test.local")
    with pytest.raises(CookieConflict):
        c.get("foo")


def test_cookies_conflict_on_subdomain():
    c = Cookies()
    c.set("foo", "bar", domain=".example.com")
    c.set("foo", "baz", domain="a.example.com")
    assert c.get("foo") in ("bar", "baz")


def test_cookies_conflict_but_same():
    c = Cookies()
    c = Cookies()
    c.set("foo", "bar", domain="example.com")
    c.set("foo", "bar", domain="test.local")
    assert c.get("foo") == "bar"


def test_cookies_pickle():
    cookies = Cookies()
    cookies.set("foo", "bar", domain="example.com")

    restored = pickle.loads(pickle.dumps(cookies))

    assert restored.get("foo", domain="example.com") == "bar"
    assert restored.jar._cookies_lock is not cookies.jar._cookies_lock


def test_curl_format_with_hostname():
    m = CurlMorsel(name="foo", value="bar", hostname="example.com")
    assert m.to_curl_format() == "example.com\tFALSE\t/\tFALSE\t0\tfoo\tbar"
    m = CurlMorsel(name="foo", value="bar", hostname="example.com", secure=True)
    assert m.to_curl_format() == "example.com\tFALSE\t/\tTRUE\t0\tfoo\tbar"
    m = CurlMorsel(name="foo", value="bar", hostname="example.com", path="/path")
    assert m.to_curl_format() == "example.com\tFALSE\t/path\tFALSE\t0\tfoo\tbar"


def test_curl_format_preserves_quoted_value():
    # A server-quoted value (e.g. Set-Cookie: token="abc 123") must keep its
    # quotes through parse -> serialize so it round-trips to the server as sent,
    # matching requests. See lexiforest/curl_cffi#414.
    line = 'example.com\tFALSE\t/\tFALSE\t0\ttoken\t"abc 123"'
    m = CurlMorsel.from_curl_format(line.encode())
    assert m.value == '"abc 123"'
    assert m.to_curl_format() == line


def test_curl_format_without_hostname():
    m = CurlMorsel(name="foo", value="bar")
    with pytest.raises(RequestsError):
        m.to_curl_format()


def test_get_dict():
    c = Cookies({"foo": "bar"})
    d = c.get_dict()
    assert d == {"foo": "bar"}

    c = Cookies({"foo": "bar", "hello": "world", "a": "b"})
    d = c.get_dict()
    assert len(d) == 3
    assert d["foo"] == "bar"
    assert d["hello"] == "world"
    assert d["a"] == "b"

    c = Cookies()
    c.set("foo", "bar", domain="example.com")
    c.set("hello", "world", domain="example.com")
    c.set("foo", "bar", domain="test.local")
    d_example = c.get_dict("example.com")
    d_test = c.get_dict("test.local")
    assert len(d_example) == 2
    assert d_example["foo"] == "bar"
    assert d_example["hello"] == "world"
    assert len(d_test) == 1
    assert d_test["foo"] == "bar"


def test_bytes_cookie_value_set_and_curl_format():
    c = Cookies()
    c.set("test", b"bytesvalue", domain=".example.com")
    assert c.get("test", domain=".example.com") == "bytesvalue"

    req = SimpleNamespace(url="https://example.com/", headers={})
    morsels = c.get_cookies_for_curl(req)
    assert len(morsels) == 1
    assert (
        morsels[0].to_curl_format()
        == ".example.com\tTRUE\t/\tFALSE\t0\ttest\tbytesvalue"
    )


def test_bytes_cookie_value_from_dict_and_list():
    c_dict = Cookies({"token": b"abc123"})
    assert c_dict.get("token") == "abc123"

    c_list = Cookies([("token", b"xyz789")])
    assert c_list.get("token") == "xyz789"


def test_bytes_cookie_value_from_cookiejar_and_morsel():
    jar = CookieJar()
    jar.set_cookie(
        Cookie(
            version=0,
            name="raw",
            value=b"val\xff",  # type: ignore[arg-type]
            port=None,
            port_specified=False,
            domain="example.com",
            domain_specified=True,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
    )
    c = Cookies(jar)
    req = SimpleNamespace(url="https://example.com/", headers={})
    morsels = c.get_cookies_for_curl(req)
    assert len(morsels) == 1
    assert morsels[0].value == "val\udcff"
    assert (
        morsels[0].to_curl_format().encode("utf-8", "surrogateescape")
        == b"example.com\tTRUE\t/\tFALSE\t0\traw\tval\xff"
    )

    c_utf8 = Cookies()
    c_utf8.set("utf8", b"val\xc3\xa9", domain="example.com")
    assert c_utf8.get("utf8", domain="example.com") == "val\u00e9"

    direct = CurlMorsel(name="foo", value=b"bar", hostname="example.com")  # type: ignore[arg-type]
    assert direct.to_curl_format() == "example.com\tFALSE\t/\tFALSE\t0\tfoo\tbar"


def test_bytes_cookie_value_sent_verbatim_over_wire():
    received: list[bytes] = []
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def serve_once():
        conn, _ = server.accept()
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            received.append(data)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        finally:
            conn.close()
            server.close()

    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()

    jar = CookieJar()
    for name, value in (("raw", b"val\xff"), ("utf8", b"val\xc3\xa9")):
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,  # type: ignore[arg-type]
                port=None,
                port_specified=False,
                domain="127.0.0.1",
                domain_specified=True,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=False,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )

    with Session() as s:
        resp = s.get(f"http://127.0.0.1:{port}/", cookies=jar)
        assert resp.status_code == 200

    thread.join(timeout=5)
    assert len(received) == 1
    cookie_lines = [
        line
        for line in received[0].split(b"\r\n")
        if line.lower().startswith(b"cookie:")
    ]
    assert len(cookie_lines) == 1
    assert b"raw=val\xff" in cookie_lines[0]
    assert b"raw=val\xc3\xbf" not in cookie_lines[0]
    assert b"utf8=val\xc3\xa9" in cookie_lines[0]
