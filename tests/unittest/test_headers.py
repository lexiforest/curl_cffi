from collections import UserList

import pytest

from curl_cffi import requests
from curl_cffi.requests import Headers
from curl_cffi.requests.exceptions import InvalidHeader
from curl_cffi.requests.utils import update_header_line


@pytest.mark.parametrize("sequence_type", [list, tuple, UserList])
@pytest.mark.parametrize(
    "items",
    [
        [("X-Foo", "bar"), ("X-Foo", "baz")],
        [(b"X-Foo", b"bar"), (b"X-Foo", b"baz")],
        ["X-Foo: bar", "X-Foo: baz"],
        [b"X-Foo: bar", b"X-Foo: baz"],
    ],
)
def test_headers_sequences(sequence_type, items):
    headers = Headers(sequence_type(items))

    assert headers.raw == [(b"X-Foo", b"bar"), (b"X-Foo", b"baz")]
    assert headers["x-foo"] == "bar, baz"


@pytest.mark.parametrize("sequence_type", [list, tuple, UserList])
def test_headers_empty_sequences(sequence_type):
    headers = Headers(sequence_type())

    assert headers.raw == []
    assert not headers


def test_headers_update_tuple():
    headers = Headers({"foo": "old"})
    headers.update((("foo", "bar"), ("baz", "qux")))

    assert headers["foo"] == "bar"
    assert headers["baz"] == "qux"


def test_headers():
    headers = Headers()
    headers["foo"] = "bar"
    headers["foo"] = "baz"
    assert headers["foo"] == "baz"
    assert headers.get("foo") == "baz"
    assert headers.get("bar") is None
    assert headers


def test_headers_none_value():
    headers = Headers({"foo": None, "bar": ""})
    assert headers.get("foo") is None
    assert headers["bar"] == ""


def test_header_output():
    headers = Headers({"X-Foo": "bar"})
    header_list = headers.multi_items()
    assert header_list[0][0] == "X-Foo"


def test_replace_header():
    header_lines = []
    update_header_line(header_lines, "content-type", "image/png")
    assert header_lines == ["content-type: image/png"]
    update_header_line(header_lines, "Content-Type", "application/json")
    assert header_lines == ["content-type: image/png"]
    update_header_line(header_lines, "Content-Type", "application/json", replace=True)
    assert header_lines == ["Content-Type: application/json"]
    update_header_line(header_lines, "Host", "example.com", replace=True)
    assert header_lines == ["Content-Type: application/json", "Host: example.com"]


def test_none_headers():
    """Allow using None to explictly remove headers"""
    headers = Headers({"Content-Type": None})
    assert headers["content-type"] is None


def test_wrapped_headers_preserve_encoding():
    headers = Headers({"foo": "bar"}, encoding="utf-8")
    wrapped_headers = Headers(headers)
    assert wrapped_headers.encoding == "utf-8"


def test_wrapped_empty_headers_preserve_encoding():
    headers = Headers({}, encoding="utf-8")
    wrapped_headers = Headers(headers)
    assert wrapped_headers.encoding == "utf-8"


def test_wrapped_headers_change_encoding():
    headers = Headers({"foo": "bar"}, encoding="utf-8")
    wrapped_headers = Headers(headers, encoding="ascii")
    assert wrapped_headers.encoding == "ascii"


INJECTED = "req-1\r\n\r\nPOST /admin HTTP/1.1\r\nHost: internal\r\nContent-Length: 0"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"headers": {"X-Request-Id": INJECTED}},
        {"headers": {"X-Request-Id": "a\nb"}},
        {"headers": {"X-Request-Id": "a\x00b"}},
        {"headers": {"X-Bad\r\n\r\nPOST /admin HTTP/1.1\r\nX-Pad": "1"}},
        {"headers": {"X-Bad:name": "1"}},
        {"referer": INJECTED},
    ],
)
def test_reject_header_injection(kwargs):
    with pytest.raises(InvalidHeader):
        requests.get("http://127.0.0.1:1/", **kwargs)


def test_reject_newline_in_method():
    with pytest.raises(InvalidHeader):
        requests.request("GET\r\n\r\nPOST /admin HTTP/1.1", "http://127.0.0.1:1/")


def test_normal_headers_still_accepted(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")),
        headers={"X-Rid": "a b\tc", "X-Empty": ""},
    )
    assert r.json()["X-rid"] == ["a b\tc"]
