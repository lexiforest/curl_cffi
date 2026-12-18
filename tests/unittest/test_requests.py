import base64
import json
import pickle
import socket
import time
from io import BytesIO
from hashlib import sha256
from threading import Thread
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from charset_normalizer import detect

import curl_cffi
from curl_cffi import Curl, CurlFollow, CurlOpt, requests
from curl_cffi.requests import RetryStrategy
from curl_cffi.const import CurlECode, CurlInfo
from curl_cffi.requests.errors import SessionClosed
from curl_cffi.requests.exceptions import (
    CertificateVerifyError,
    RequestException,
    ConnectionError,
    HTTPError,
    ImpersonateError,
    TooManyRedirects,
    UnrewindableBodyError,
)
from curl_cffi.requests.models import Response
from curl_cffi.requests.streams import _IterableReader
from curl_cffi.utils import CurlCffiWarning


def test_head(server):
    r = requests.head(str(server.url))
    assert r.status_code == 200


def test_get(server):
    r = requests.get(str(server.url))
    assert r.status_code == 200


def test_direct_import(server):
    r = curl_cffi.get(str(server.url))
    assert r.status_code == 200


def test_post_dict(server):
    r = requests.post(str(server.url.copy_with(path="/echo_body")), data={"foo": "bar"})
    assert r.status_code == 200
    assert r.content == b"foo=bar"


def test_response_request_body(server):
    r = requests.post(str(server.url.copy_with(path="/echo_body")), data={"foo": "bar"})
    assert r.request is not None
    assert r.request.body == b"foo=bar"

    r = requests.post(str(server.url.copy_with(path="/echo_body")), json={"foo": "bar"})
    assert r.request is not None
    assert r.request.body == b'{"foo":"bar"}'

    r = requests.get(str(server.url))
    assert r.request is not None
    assert r.request.body is None


def test_response_pickle(server):
    url = str(server.url.copy_with(path="/set_cookies"))
    response = requests.get(url)
    expected_text = response.text

    restored = pickle.loads(pickle.dumps(response))

    assert restored.url == response.url
    assert restored.content == response.content
    assert restored.text == expected_text
    assert restored.status_code == response.status_code
    assert restored.headers == response.headers
    assert restored.cookies["foo"] == "bar"
    assert restored.request.url == response.request.url
    assert restored.curl is None


def test_callback(server):
    buffer = BytesIO()
    r = requests.post(
        str(server.url.copy_with(path="/echo_body")),
        data={"foo": "bar"},
        content_callback=buffer.write,
    )
    assert r.status_code == 200
    assert buffer.getvalue() == b"foo=bar"


def test_callback_keyboard_interrupt(server):
    def callback(data: bytes):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        requests.get(str(server.url), content_callback=callback)


def test_post_large_body(server):
    bar = "a" * 100000
    r = requests.post(str(server.url.copy_with(path="/echo_body")), json={"foo": bar})
    assert r.status_code == 200
    assert r.json()["foo"] == bar


def test_post_str(server):
    r = requests.post(
        str(server.url.copy_with(path="/echo_body")), data='{"foo": "bar"}'
    )
    assert r.status_code == 200
    assert r.content == b'{"foo": "bar"}'


def test_post_no_body(server):
    r = requests.post(str(server.url), headers={"Content-Type": "application/json"})
    assert r.status_code == 200
    r = requests.post(str(server.url), headers={"Content-Length": "0"})
    assert r.status_code == 200


def test_post_json(server):
    r = requests.post(str(server.url.copy_with(path="/echo_body")), json={"foo": "bar"})
    assert r.status_code == 200
    assert r.content == b'{"foo":"bar"}'
    r = requests.post(str(server.url.copy_with(path="/echo_body")), json={})
    assert r.status_code == 200
    assert r.content == b"{}"


def test_post_form(server):
    r = requests.post(str(server.url.copy_with(path="/echo_body")), data={"foo": "bar"})
    assert r.status_code == 200
    assert r.content == b"foo=bar"

    data = [("foo", 7), ("foo", 8), ("bar", 9)]
    r = requests.post(str(server.url.copy_with(path="/echo_body")), data=data)
    assert r.status_code == 200
    assert r.content == b"foo=7&foo=8&bar=9"

    data = [("foo[]", 7), ("foo[]", 8), ("bar", 9)]
    r = requests.post(str(server.url.copy_with(path="/echo_body")), data=data)
    assert r.status_code == 200
    assert r.content == b"foo%5B%5D=7&foo%5B%5D=8&bar=9"


def test_post_iterable_body(server):
    def gen():
        yield b"foo"
        yield b"x" * 200000
        yield b"bar"

    r = requests.post(str(server.url.copy_with(path="/echo_body")), content=gen())
    assert r.status_code == 200
    assert r.content == b"foo" + b"x" * 200000 + b"bar"


def test_post_file_like_body(server, tmp_path):
    path = tmp_path / "body.bin"
    path.write_bytes(b"streamed-from-file")

    with path.open("rb") as f:
        r = requests.post(str(server.url.copy_with(path="/echo_body")), content=f)
    assert r.status_code == 200
    assert r.content == b"streamed-from-file"


def test_file_like_content_overrides_content_length(server, tmp_path):
    path = tmp_path / "body.bin"
    path.write_bytes(b"streamed-from-file")

    with path.open("rb") as f:
        r = requests.post(
            str(server.url.copy_with(path="/echo_body")),
            content=f,
            headers={"Content-Length": "1"},
        )

    assert r.request.headers["Content-Length"] == str(len(b"streamed-from-file"))
    assert r.content == b"streamed-from-file"


def test_post_content_chunk_list(server):
    r = requests.post(
        str(server.url.copy_with(path="/echo_body")),
        content=[b"foo", b"bar"],
    )
    assert r.content == b"foobar"


def test_sync_session_rejects_async_content(server):
    async def content():
        yield b"raw"

    with pytest.raises(TypeError):
        requests.post(str(server.url), content=content())


def test_iterable_reader_returns_available_chunk_immediately():
    consumed = []

    def chunks():
        consumed.append("first")
        yield b"foo"
        consumed.append("second")
        yield b"bar"

    reader = _IterableReader(chunks())
    assert reader.read(65536) == b"foo"
    assert consumed == ["first"]
    assert reader.read(65536) == b"bar"


def test_seekable_content_rewinds_for_redirect(server, tmp_path):
    path = tmp_path / "redirect-body.bin"
    path.write_bytes(b"skip-streamed-body")

    with path.open("rb") as f:
        f.seek(5)
        r = requests.post(
            str(server.url.copy_with(path="/redirect_307")),
            content=f,
            allow_redirects=True,
        )
    assert r.content == b"streamed-body"


def test_one_shot_content_redirect_is_unrewindable(server):
    with pytest.raises(UnrewindableBodyError):
        requests.post(
            str(server.url.copy_with(path="/redirect_307")),
            content=iter([b"streamed-body"]),
            allow_redirects=True,
        )


def test_seekable_content_rewinds_for_retry(server, tmp_path):
    path = tmp_path / "retry-body.bin"
    path.write_bytes(b"retry-file-body")
    url = server.url.copy_with(path="/retry_body", query=f"key={uuid4().hex}".encode())

    with (
        path.open("rb") as f,
        requests.Session(retry=1, raise_for_status=True) as session,
    ):
        r = session.post(str(url), content=f)
    assert r.content == b"retry-file-body"


def test_one_shot_content_is_not_retried(server):
    url = server.url.copy_with(path="/retry_body", query=f"key={uuid4().hex}".encode())

    with (
        requests.Session(retry=1, raise_for_status=True) as session,
        pytest.raises(UnrewindableBodyError),
    ):
        session.post(str(url), content=iter([b"important-body"]))


def test_post_redirect_to_get(server):
    url = str(server.url.copy_with(path="/redirect_then_echo_headers"))
    r = requests.post(url, data={"foo": "bar"}, allow_redirects=True, debug=True)
    headers = r.json()
    # print(headers)
    assert headers.get("Content-length") is None


def test_put_json(server):
    r = requests.put(str(server.url.copy_with(path="/echo_body")), json={"foo": "bar"})
    assert r.status_code == 200
    assert r.content == b'{"foo":"bar"}'


def test_delete(server):
    r = requests.delete(str(server.url.copy_with(path="/echo_body")))
    assert r.status_code == 200


def test_non_post_with_bodies(server):
    r = requests.get(str(server.url.copy_with(path="/echo_path")), data="foo")
    assert r.json()["method"] == "GET"
    r = requests.put(str(server.url.copy_with(path="/echo_path")), data="foo")
    assert r.json()["method"] == "PUT"
    r = requests.delete(str(server.url.copy_with(path="/echo_path")), data="foo")
    assert r.json()["method"] == "DELETE"


def test_options(server):
    r = requests.options(str(server.url.copy_with(path="/echo_body")))
    assert r.status_code == 200


def test_params(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_params")), params={"foo": "bar"}
    )
    assert r.content == b'{"params": {"foo": ["bar"]}}'


def test_update_params(server):
    # The param is new, just append it
    r = requests.get(
        str(server.url.copy_with(path="/echo_params")), params={"foo": "bar"}
    )
    assert r.content == b'{"params": {"foo": ["bar"]}}'

    # The old param is already multiple, append it, too
    r = requests.get(
        str(server.url.copy_with(path="/echo_params", query=b"foo=1&foo=2")),
        params={"foo": 3},
    )
    assert r.content == b'{"params": {"foo": ["1", "2", "3"]}}'

    # 1 to 1 mapping, we have to update it.
    r = requests.get(
        str(server.url.copy_with(path="/echo_params", query=b"foo=z")),
        params={"foo": "bar"},
    )
    assert r.content == b'{"params": {"foo": ["bar"]}}'

    # does not break old ones
    r = requests.get(
        str(server.url.copy_with(path="/echo_params", query=b"a=1&a=2&foo=z")),
        params={"foo": "bar"},
    )
    assert r.content == b'{"params": {"a": ["1", "2"], "foo": ["bar"]}}'

    r = requests.get(
        str(server.url.copy_with(path="/echo_params", query=b"a=1&a=2&foo=z")),
        params=[("foo", "1"), ("foo", "2")],
    )
    assert r.content == b'{"params": {"a": ["1", "2"], "foo": ["z", "1", "2"]}}'

    # empty values should be kept
    r = requests.get(
        str(server.url.copy_with(path="/echo_params", query=b"a=")),
        params=[("foo", "1"), ("foo", "2")],
    )
    assert r.content == b'{"params": {"a": [""], "foo": ["1", "2"]}}'


def test_url_encode(server):
    # https://github.com/lexiforest/curl_cffi/issues/394

    # FIXME: should use server.url, but it always encode

    # should not change
    url = "http://127.0.0.1:8008/%2f%2f%2f"
    r = requests.get(url)
    assert r.url == url

    url = "http://127.0.0.1:8008/imaginary-pagination:7"
    r = requests.get(str(url))
    assert r.url == url

    url = "http://127.0.0.1:8008/post.json?limit=1&tags=foo&page=0"
    r = requests.get(str(url))
    assert r.url == url

    # Non-ASCII URL should be percent encoded as UTF-8 sequence
    non_ascii_url = "http://127.0.0.1:8008/search?q=测试"
    encoded_non_ascii_url = "http://127.0.0.1:8008/search?q=%E6%B5%8B%E8%AF%95"

    r = requests.get(non_ascii_url)
    assert r.url == encoded_non_ascii_url

    r = requests.get(encoded_non_ascii_url)
    assert r.url == encoded_non_ascii_url

    # should be quoted
    url = "http://127.0.0.1:8008/e x a m p l e"
    quoted = "http://127.0.0.1:8008/e%20x%20a%20m%20p%20l%20e"
    r = requests.get(str(url))
    assert r.url == quoted

    # I have seen discussions that ask how to prevent requests from quoting unwanted
    # parts, like `:`. So, let's make it explicit that you want to quote some chars.
    #
    # See:
    # 1. https://stackoverflow.com/q/57365497/1061155
    # 2. https://stackoverflow.com/q/23496750/1061155

    url = "http://127.0.0.1:8008/imaginary-pagination:7"
    quoted = "http://127.0.0.1:8008/imaginary-pagination%3A7"
    r = requests.get(url, quote=":")
    assert r.url == quoted

    url = "http://127.0.0.1:8008/post.json?limit=1&tags=id:<1000&page=0"
    quoted = "http://127.0.0.1:8008/post.json?limit=1&tags=id%3A%3C1000&page=0"
    r = requests.get(url, quote=":")
    assert r.url == quoted

    # Do not quote at all
    url = "http://127.0.0.1:8008/query={}"
    quoted = "http://127.0.0.1:8008/query=%7B%7D"
    r = requests.get(url)
    assert r.url == quoted
    r = requests.get(url, quote=False)
    assert r.url == url

    # Do not unquote
    url = "http://127.0.0.1:8008/path?token=example%7C2024-10-20T10%3A00%3A00Z"
    r = requests.get(url)
    print(r.url)
    assert r.url == url

    # empty values should be kept
    url = "http://127.0.0.1:8008/api?param1=value1&param2=&param3=value3"
    r = requests.get(url)
    assert r.url == url

    # path should not be unquoted when params supplied
    url = "http://127.0.0.1:8008/anything/%2F%3Dsilly%3D%2F"
    r = requests.get(url)
    assert r.url == url
    params = {"foo": "bar"}
    r = requests.get(url, params=params)
    assert r.url == url + "?foo=bar"


def test_headers(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")), headers={"foo": "bar"}
    )
    headers = r.json()
    assert headers["Foo"][0] == "bar"


def test_empty_header_included(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")),
        headers={"foo": "bar", "xxx": ""},
    )
    headers = r.json()
    assert headers["Foo"][0] == "bar"
    assert headers["Xxx"][0] == ""


def test_explict_remove_header(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")), json={"foo": "bar"}
    )
    headers = r.json()
    assert headers["Content-type"][0] == "application/json"
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")),
        json={"foo": "bar"},
        headers={"Content-Type": None},
    )
    headers = r.json()
    assert "Content-type" not in headers


def test_expect_header_omitted(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")), headers={"expect": "100"}
    )
    headers = r.json()
    assert "Expect" not in headers


def test_accept_header_not_added(server):
    r = requests.get(str(server.url.copy_with(path="/echo_headers")))
    headers = r.json()
    assert "Accept" not in headers


def test_charset_parse(server):
    r = requests.get(str(server.url.copy_with(path="/gbk")))
    assert r.encoding == "gbk"


@pytest.mark.parametrize("media_type", ["text/plain", "application/json"])
@pytest.mark.parametrize(
    "parameter, encoding",
    [
        ("charset=gb2312", "gb2312"),
        ('charset="gb2312"', "gb2312"),
        ("charset='gb2312'", "gb2312"),
        ("charset = gb2312", "gb2312"),
        ("charset\t=\tgb2312", "gb2312"),
        ("Charset=gb2312", "gb2312"),
        ('CHARSET="GB2312"', "GB2312"),
        ('ChArSeT = "Gb2312"', "Gb2312"),
        ('charset="gb2312"; format=flowed', "gb2312"),
        ('format=flowed; charset="gb2312"', "gb2312"),
    ],
)
def test_response_charset_formats(media_type, parameter, encoding):
    r = Response()
    r.headers["Content-Type"] = f"{media_type}; {parameter}"
    text = '{"foo":"中文"}'
    r.content = text.encode("gb2312")

    assert r.charset_encoding == encoding
    assert r.encoding == encoding
    if media_type == "application/json":
        assert r.json() == {"foo": "中文"}
    assert r.text == text


@pytest.mark.parametrize(
    "content_type",
    [None, "", "text/plain", "text/plain; charset=", 'text/plain; charset=""'],
)
def test_response_charset_missing(content_type):
    r = Response()
    if content_type is not None:
        r.headers["Content-Type"] = content_type
    r.content = "中文".encode()

    assert r.charset_encoding is None
    assert r.encoding == "utf-8"
    assert r.text == "中文"


def test_json_charset_parse():
    r = Response()
    r.headers["Content-Type"] = "application/json; charset=gb2312"
    r.content = b'{"foo":"\xd6\xd0\xce\xc4"}'
    assert r.json()["foo"] == "\u4e2d\u6587"


def test_json_bytes_bom_parse():
    r = Response()
    r.headers["Content-Type"] = "application/json"
    r.content = b'\xef\xbb\xbf{"foo":"bar"}'
    assert r.json()["foo"] == "bar"


def test_json_kwargs_with_orjson():
    # Regression test for gh #639: Response.json() forwards kwargs to loads(),
    # but orjson.loads() takes no keyword arguments. When orjson is installed
    # this used to raise TypeError, making behavior depend on whether orjson
    # happens to be present. Passing kwargs must fall back to stdlib json.
    from decimal import Decimal

    r = Response()
    r.headers["Content-Type"] = "application/json"
    r.content = b'{"price": 1.1}'
    parsed = r.json(parse_float=Decimal)
    assert parsed["price"] == Decimal("1.1")
    assert isinstance(parsed["price"], Decimal)


def test_response_is_redirect():
    for status_code in (301, 302, 303, 307, 308):
        r = Response()
        r.status_code = status_code
        r.headers["Location"] = "/"
        assert r.is_redirect

    r = Response()
    r.status_code = 304
    r.headers["Location"] = "/"
    assert not r.is_redirect


def test_charset_default_encoding(server):
    r = requests.get(
        str(server.url.copy_with(path="/windows1251")), default_encoding="windows-1251"
    )
    assert r.encoding == "windows-1251"


def test_session_default_encoding(server):
    with requests.Session(default_encoding="latin-1") as s:
        r = s.get(str(server.url.copy_with(path="/json")))
    assert r.encoding == "latin-1"


def test_charset_default_encoding_autodetect(server):
    def autodetect(content):
        return detect(content).get("encoding")

    r = requests.get(
        str(server.url.copy_with(path="/windows1251")), default_encoding=autodetect
    )
    assert r.encoding == "windows-1251"


def test_content_type_header_with_json(server):
    # FIXME: this actually does not work, because the test server uvicorn will merge
    # Content-Type headers, so it always works even if there is duplicate headers.
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")),
        json={"foo": "bar"},
        headers={"content-type": "application/json"},
    )
    headers = r.json()
    assert len(headers["Content-type"]) == 1
    assert headers["Content-type"][0] == "application/json"
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")),
        json={"foo": "bar"},
        headers={"content-type": "application/json"},
    )
    headers = r.json()
    assert len(headers["Content-type"]) == 1
    assert headers["Content-type"][0] == "application/json"


def test_cookies(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_cookies")),
        cookies={"foo": "bar", "hello": "world"},
    )
    cookies = r.json()
    assert cookies["foo"] == "bar"


def test_cookies_update_disabled(server):
    s = requests.Session()

    set_url = str(server.url.copy_with(path="/unique_cookie"))

    r = s.get(set_url)
    assert r.cookies["foo"] == s.cookies["foo"]
    old_cookie = r.cookies["foo"]

    # Let's start discarding cookies
    s.discard_cookies = True
    r = s.get(set_url)
    assert r.cookies["foo"] != s.cookies["foo"]
    assert old_cookie == s.cookies["foo"]

    # The behavior can be reverted
    s.discard_cookies = False
    r = s.get(set_url)
    assert r.cookies["foo"] == s.cookies["foo"]
    old_cookie = r.cookies["foo"]

    # Also works as request parameter
    r = s.get(set_url, discard_cookies=True)
    assert r.cookies["foo"] != s.cookies["foo"]
    assert old_cookie == s.cookies["foo"]


def test_secure_cookies(server):
    with pytest.warns(CurlCffiWarning, match="changed"):
        r = requests.get(
            str(server.url.copy_with(path="/echo_cookies")),
            cookies={"__Secure-foo": "bar", "__Host-hello": "world"},
        )
        cookies = r.json()
        assert cookies["__Secure-foo"] == "bar"
        assert cookies["__Host-hello"] == "world"


def test_auth(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")), auth=("foo", "bar")
    )
    assert r.status_code == 200
    assert (
        r.json()["Authorization"][0] == f"Basic {base64.b64encode(b'foo:bar').decode()}"
    )


def test_timeout(server):
    with pytest.raises(requests.RequestsError):
        requests.get(str(server.url.copy_with(path="/slow_response")), timeout=0.1)


def test_session_timeout(server):
    with pytest.raises(requests.RequestsError):
        requests.Session(timeout=0.1).get(
            str(server.url.copy_with(path="/slow_response"))
        )


def test_session_retry(server):
    fail_key = uuid4().hex
    fail_url = str(
        server.url.copy_with(path="/retry_once", query=f"key={fail_key}".encode())
    )
    with pytest.raises(HTTPError):  # noqa: SIM117
        with requests.Session(raise_for_status=True) as s:
            s.get(fail_url)

    retry_key = uuid4().hex
    retry_url = str(
        server.url.copy_with(path="/retry_once", query=f"key={retry_key}".encode())
    )
    with requests.Session(retry=1, raise_for_status=True) as s:
        r = s.get(retry_url)
    assert r.status_code == 200
    assert r.content == b"ok"


@pytest.mark.parametrize(
    ("forcelist", "raise_for_status", "status", "fail_times", "expected"),
    [
        # Opt-in: without a forcelist, a 503 is returned as is.
        ((), False, 503, 999, (False, 503, "1")),
        ((503,), False, 503, 1, (False, 200, "2")),
        # Once retries are exhausted, the last response is returned.
        ((503,), False, 503, 999, (False, 503, "3")),
        # With raise_for_status, only the listed statuses are retried.
        ([503], True, 503, 1, (False, 200, "2")),
        ((503,), True, 503, 999, (True, 503, "3")),
        ((503,), True, 404, 999, (True, 404, "1")),
    ],
)
def test_status_forcelist(
    retry_status_url, forcelist, raise_for_status, status, fail_times, expected
):
    url = retry_status_url(status=status, fail_times=fail_times)
    strategy = RetryStrategy(count=2, status_forcelist=forcelist)
    with requests.Session(retry=strategy, raise_for_status=raise_for_status) as s:
        try:
            r, raised = s.get(url), False
        except HTTPError as e:
            r, raised = e.response, True
    assert (raised, r.status_code, r.headers["x-request-count"]) == expected


@pytest.mark.parametrize(
    ("retry_after", "sleeps"),
    [
        (lambda: "0.3", [0.3]),
        (lambda: "-1", []),
        # Invalid values fall back to the backoff delay.
        (lambda: "inf", [0.5]),
        (lambda: "soon", [0.5]),
        (lambda: "1000", [10]),  # capped at retry_after_max
        (lambda: "Wed, 21 Oct 2015 07:28:00 GMT", []),
        (
            lambda: format_datetime(
                datetime.now(timezone.utc) + timedelta(seconds=5), usegmt=True
            ),
            [pytest.approx(5, abs=1.5)],
        ),
    ],
)
def test_status_forcelist_retry_after(
    retry_status_url, monkeypatch, retry_after, sleeps
):
    slept = []
    monkeypatch.setattr(
        "curl_cffi.requests.session.time", SimpleNamespace(sleep=slept.append)
    )
    url = retry_status_url(fail_times=1, retry_after=retry_after())
    strategy = RetryStrategy(
        count=1, delay=0.5, status_forcelist=(503,), retry_after_max=10
    )
    with requests.Session(retry=strategy) as s:
        assert s.get(url).status_code == 200
    assert slept == sleeps


@pytest.mark.parametrize(
    ("strategy", "error"),
    [
        (RetryStrategy(count=1, status_forcelist=(700,)), ValueError),
        (RetryStrategy(count=1, status_forcelist=("503",)), ValueError),
        (RetryStrategy(count=1, status_forcelist=503), TypeError),  # type: ignore
        (RetryStrategy(count=1, retry_after_max=-1), ValueError),
    ],
)
def test_status_forcelist_invalid(strategy, error):
    with pytest.raises(error):
        requests.Session(retry=strategy)


def test_status_forcelist_stream(retry_status_url):
    url = retry_status_url(status=503, fail_times=1)
    strategy = RetryStrategy(count=2, status_forcelist=(503,))
    with requests.Session(retry=strategy) as s, s.stream("GET", url) as r:
        content = b"".join(r.iter_content())
    assert r.status_code == 200
    assert content == b"ok"
    assert r.headers["x-request-count"] == "2"


def test_post_timeout(server):
    with pytest.raises(requests.RequestsError):
        requests.post(str(server.url.copy_with(path="/slow_response")), timeout=0.1)


def test_not_follow_redirects(server):
    r = requests.get(
        str(server.url.copy_with(path="/redirect_301")), allow_redirects=False
    )
    assert r.status_code == 301
    assert r.redirect_count == 0
    assert r.history == []
    assert r.content == b"Redirecting..."


def test_follow_redirects(server):
    url = str(server.url.copy_with(path="/redirect_301"))
    r = requests.get(url, allow_redirects=True)
    assert r.status_code == 200
    assert r.redirect_count == 1
    assert len(r.history) == 1
    assert isinstance(r.history[0], Response)
    assert r.history[0].url == url
    assert r.history[0].status_code == 301
    assert r.history[0].headers["location"] == "/"
    assert r.history[0].is_redirect
    assert r.history[0].content == b""


def test_multiple_redirect_history(server):
    url = str(server.url.copy_with(path="/redirect_to")) + "?to=/redirect_301"
    intermediate_url = str(server.url.copy_with(path="/redirect_301"))
    r = requests.get(url)

    assert [response.status_code for response in r.history] == [301, 301]
    assert [response.url for response in r.history] == [url, intermediate_url]
    assert all(response.history == [] for response in r.history)


def test_too_many_redirects(server):
    with pytest.raises(requests.RequestsError) as e:
        requests.get(str(server.url.copy_with(path="/redirect_loop")), max_redirects=2)
    assert isinstance(e.value, TooManyRedirects)
    assert e.value.code == CurlECode.TOO_MANY_REDIRECTS
    assert isinstance(e.value.response, Response)
    assert e.value.response.status_code == 301
    assert len(e.value.response.history) == 2


def test_safe_redirect_blocks_private_ip(server, https_server):
    """CurlFollow.SAFE should reject redirects to private/loopback IPs."""
    public_redirect = str(server.url.copy_with(path="/redirect_to"))
    target = str(https_server.url.copy_with(path="/"))
    url = public_redirect + f"?to={target}"
    r = requests.get(url, allow_redirects=True, verify=False)
    assert r.status_code == 200
    assert r.redirect_count == 1

    with pytest.raises(requests.RequestsError) as exc_info:
        requests.get(url, allow_redirects=CurlFollow.SAFE, verify=False)
    assert exc_info.value.code == CurlECode.COULDNT_CONNECT


def test_safe_redirect_string(server, https_server):
    """The string 'safe' should behave the same as CurlFollow.SAFE."""
    target = str(https_server.url.copy_with(path="/"))
    url = str(server.url.copy_with(path="/redirect_to")) + f"?to={target}"
    with pytest.raises(requests.RequestsError) as exc_info:
        requests.get(url, allow_redirects="safe", verify=False)
    assert exc_info.value.code == CurlECode.COULDNT_CONNECT


def test_verify(https_server):
    with pytest.raises(CertificateVerifyError) as exc_info:
        requests.get(str(https_server.url), verify=True)
    assert exc_info.value.code == CurlECode.PEER_FAILED_VERIFICATION


def test_verify_false(https_server):
    r = requests.get(str(https_server.url), verify=False)
    assert r.status_code == 200


def test_verify_false_skips_cainfo(https_server, tmp_path):
    cacert_path = tmp_path / "custom_ca.pem"
    cacert_path.write_text("", encoding="utf-8")
    curl = Curl(cacert=str(cacert_path))
    with requests.Session(
        curl=curl,
        verify=False,
        curl_infos=[CurlInfo.CAINFO],
    ) as s:
        r = s.get(str(https_server.url))
    assert r.status_code == 200
    assert r.infos[CurlInfo.CAINFO] != str(cacert_path).encode()


def test_referer(server):
    r = requests.get(
        str(server.url.copy_with(path="/echo_headers")), referer="http://example.com"
    )
    headers = r.json()
    assert headers["Referer"][0] == "http://example.com"


#######################################################################################
# testing response
#######################################################################################


def test_redirect_url(server):
    r = requests.get(
        str(server.url.copy_with(path="/redirect_301")), allow_redirects=True
    )
    assert r.url == str(server.url.copy_with(path="/"))


def test_response_headers(server):
    r = requests.get(str(server.url.copy_with(path="/set_headers")))
    assert r.headers.get_list("x-test") == ["test", "test2"]


def test_response_cookies(server):
    s = requests.Session(cookies={"old": "bar"})
    r = s.get(str(server.url.copy_with(path="/set_cookies")))

    # set-cookies from response
    assert r.cookies["foo"] == "bar"
    assert s.cookies["foo"] == "bar"

    # session cookies not in response object
    assert r.cookies.get("old") is None

    # non-exist cookies
    assert r.cookies.get("xxx") is None


@pytest.mark.parametrize(
    "value", ["bar", '"value"', '"hello world"', '""', r'"a\"b"', r'"\141"']
)
@pytest.mark.parametrize("discard_cookies", [False, True])
def test_response_cookie_preserves_value(server, value, discard_cookies):
    with requests.Session(discard_cookies=discard_cookies) as session:
        response = session.get(
            str(server.url.copy_with(path="/set_cookies")), params={"value": value}
        )
        assert response.cookies["foo"] == value
        if discard_cookies:
            assert session.cookies.get("foo") is None
        else:
            assert session.cookies["foo"] == value

        replay = session.get(
            str(server.url.copy_with(path="/echo_cookies")), cookies=response.cookies
        )
        assert replay.json()["foo"] == value


def test_elapsed(server):
    r = requests.get(str(server.url.copy_with(path="/slow_response")))
    assert r.elapsed.total_seconds() > 0.1


def test_reason(server):
    r = requests.get(
        str(server.url.copy_with(path="/redirect_301")), allow_redirects=False
    )
    assert r.reason == "Moved Permanently"
    r = requests.get(
        str(server.url.copy_with(path="/redirect_301")), allow_redirects=True
    )
    assert r.status_code == 200
    assert r.reason == "OK"


def test_raise_for_status(server):
    r = requests.get(str(server.url.copy_with(path="/status/400")))
    assert r.status_code == 400
    try:
        r.raise_for_status()
    except HTTPError as e:
        assert e.response.status_code == 400  # type: ignore


#######################################################################################
# testing session
#######################################################################################


def test_session_explicitly(server):
    s = requests.Session()
    r = s.get(str(server.url))
    assert r.status_code == 200


def test_session_options(server):
    s = requests.Session()
    r = s.options(str(server.url))
    assert r.status_code == 200


def test_session_base_url(server):
    s = requests.Session(
        base_url=str(server.url.copy_with(path="/a/b", params={"foo": "bar"}))
    )

    # target path is empty
    r = s.get("")
    assert r.url == s.base_url

    # target path only has params
    r = s.get("", params={"hello": "world"})
    assert r.url == str(server.url.copy_with(path="/a/b", params={"hello": "world"}))

    # target path is a relative path without starting /
    r = s.get("x")
    assert r.url == str(server.url.copy_with(path="/a/x"))
    r = s.get("x", params={"hello": "world"})
    assert r.url == str(server.url.copy_with(path="/a/x", params={"hello": "world"}))

    # target path is a relative path with starting /
    r = s.get("/x")
    assert r.url == str(server.url.copy_with(path="/x"))
    r = s.get("/x", params={"hello": "world"})
    assert r.url == str(server.url.copy_with(path="/x", params={"hello": "world"}))

    # target path is an absolute url
    r = s.get(str(server.url.copy_with(path="/x/y")))
    assert r.url == str(server.url.copy_with(path="/x/y"))


def test_session_update_parms(server):
    s = requests.Session(params={"old": "day"})
    r = s.get(str(server.url.copy_with(path="/echo_params")), params={"foo": "bar"})
    assert r.content == b'{"params": {"old": ["day"], "foo": ["bar"]}}'


def test_session_preset_cookies(server):
    s = requests.Session(cookies={"foo": "bar"})
    # send requests with other cookies
    r = s.get(
        str(server.url.copy_with(path="/echo_cookies")), cookies={"hello": "world"}
    )
    cookies = r.json()

    # old cookies should be persisted
    assert cookies["foo"] == "bar"

    # new cookies should be added
    assert cookies["hello"] == "world"

    # XXX: request cookies will always be added to the entire session
    # request cookies should not be added to session cookiejar
    # assert s.cookies.get("hello") is None

    # but you can override
    r = s.get(
        str(server.url.copy_with(path="/echo_cookies")), cookies={"foo": "notbar"}
    )
    cookies = r.json()
    assert cookies["foo"] == "notbar"


def test_delete_cookies(server):
    s = requests.Session()
    s.get(str(server.url.copy_with(path="/set_cookies")))
    assert s.cookies["foo"] == "bar"
    s.get(str(server.url.copy_with(path="/delete_cookies")))
    assert not s.cookies.get("foo")


def test_delete_cookies_before_redirect(server):
    s = requests.Session()
    s.get(str(server.url.copy_with(path="/set_cookies")))
    assert s.cookies["foo"] == "bar"
    r = s.get(str(server.url.copy_with(path="/delete_cookies_then_redirect")))
    assert "foo" not in r.json()
    assert not s.cookies.get("foo")


def test_cookie_domains(server):
    s = requests.Session()
    s.cookies.set("foo", "bar", domain="example.com")
    s.cookies.set("foo2", "bar", domain="127.0.0.1")
    # send requests with other cookies
    r = s.get(
        str(server.url.copy_with(path="/echo_cookies")), cookies={"hello": "world"}
    )
    cookies = r.json()
    # only specific domains should be there
    assert "foo" not in cookies
    assert cookies["foo2"] == "bar"
    # new cookies should be added
    assert cookies["hello"] == "world"


def test_session_cookies(server):
    s = requests.Session()
    # let the server set cookies
    r = s.get(str(server.url.copy_with(path="/set_cookies")))
    assert s.cookies["foo"] == "bar"
    # send requests with other cookies
    r = s.get(
        str(server.url.copy_with(path="/echo_cookies")), cookies={"hello": "world"}
    )
    cookies = r.json()
    # old cookies should be persisted
    assert cookies["foo"] == "bar"
    # new cookies should be added
    assert cookies["hello"] == "world"


def test_cookies_after_redirect(server):
    s = requests.Session(debug=True)
    r = s.get(
        str(server.url.copy_with(path="/redirect_then_echo_cookies")),
        cookies={"foo": "bar"},
    )
    assert r.json()["foo"] == "bar"


def test_cookies_with_special_chars(server):
    s = requests.Session()
    r = s.get(str(server.url.copy_with(path="/set_special_cookies")))
    assert s.cookies["foo"] == "bar space"
    r = s.get(str(server.url.copy_with(path="/echo_cookies")))
    assert r.json()["foo"] == "bar space"


# https://github.com/lexiforest/curl_cffi/issues/119
def test_cookies_mislead_by_host(server):
    s = requests.Session(debug=True)
    s.curl.setopt(CurlOpt.RESOLVE, ["example.com:8008:127.0.0.1"])
    s.cookies.set("foo", "bar")
    print("URL is: ", str(server.url))
    # TODO: replace hard-coded url with server.url.replace(host="example.com")
    r = s.get("http://example.com:8008", headers={"Host": "example.com"})
    r = s.get(str(server.url.copy_with(path="/echo_cookies")))
    assert r.json()["foo"] == "bar"


# https://github.com/lexiforest/curl_cffi/issues/119
def test_cookies_redirect_to_another_domain(server):
    s = requests.Session()
    s.curl.setopt(CurlOpt.RESOLVE, ["google.com:8008:127.0.0.1"])
    s.cookies.set("foo", "google.com", domain="google.com")
    r = s.get(
        str(server.url.copy_with(path="/redirect_to")),
        params={"to": "http://google.com:8008/echo_cookies"},
    )
    cookies = r.json()
    assert cookies["foo"] == "google.com"


# https://github.com/lexiforest/curl_cffi/issues/119
def test_cookies_wo_hostname_redirect_to_another_domain(server):
    s = requests.Session(debug=True)
    s.curl.setopt(
        CurlOpt.RESOLVE,
        [
            "example.com:8008:127.0.0.1",
            "google.com:8008:127.0.0.1",
        ],
    )
    s.cookies.set("foo", "bar")
    s.cookies.set("hello", "world", domain="google.com")
    r = s.get(
        # str(server.url.copy_with(path="/redirect_to")),
        "http://example.com:8008/redirect_to",
        params={"to": "http://google.com:8008/echo_cookies"},
    )
    cookies = r.json()
    # cookies without domains are bound to the first domain, which is example.com in
    # this case.
    assert len(cookies) == 1
    assert cookies["hello"] == "world"


# https://github.com/lexiforest/curl_cffi/issues/39
def test_post_body_cleaned(server):
    s = requests.Session()
    # POST with body
    r = s.post(str(server.url), json={"foo": "bar"})
    # GET request with echo_body
    assert s.curl._is_cert_set is False
    r = s.get(str(server.url.copy_with(path="/echo_body")))
    # ensure body is empty
    assert r.content == b""


# https://github.com/lexiforest/curl_cffi/issues/16
def test_session_with_headers(server):
    s = requests.Session()
    r = s.get(str(server.url), headers={"Foo": "bar"})
    r = s.get(str(server.url), headers={"Foo": "baz"})
    assert r.status_code == 200


# https://github.com/lexiforest/curl_cffi/pull/171
def test_session_with_hostname_proxies(server, proxy_server):
    proxies = {
        f"all://{server.url.host}": f"http://{proxy_server.flags.hostname}:{proxy_server.flags.port}"
    }
    s = requests.Session(proxies=proxies)
    url = str(server.url.copy_with(path="/echo_headers"))
    r = s.get(url)
    assert r.text == "Hello from man in the middle"


# https://github.com/lexiforest/curl_cffi/pull/171
def test_session_with_http_proxies(server, proxy_server):
    proxies = {
        "http": f"http://{proxy_server.flags.hostname}:{proxy_server.flags.port}"
    }
    s = requests.Session(proxies=proxies)
    url = str(server.url.copy_with(path="/echo_headers"))
    r = s.get(url)
    assert r.text == "Hello from man in the middle"


# https://github.com/lexiforest/curl_cffi/pull/171
def test_session_with_all_proxies(server, proxy_server):
    proxies = {"all": f"http://{proxy_server.flags.hostname}:{proxy_server.flags.port}"}
    s = requests.Session(proxies=proxies)
    url = str(server.url.copy_with(path="/echo_headers"))
    r = s.get(url)
    assert r.text == "Hello from man in the middle"


# The test server answers an absolute-form request as a proxy would, so the
# body tells whether a request went through the proxy or straight to it.


@pytest.mark.parametrize("prefix", [b"TTP/1.1", b"TP/1.1", b"INVALID"])
def test_malformed_proxy_status_line_raises_curl_error(prefix):
    # Some proxies answer CONNECT with a broken status line, e.g. missing the
    # leading `H`. curl rejects it, and that error must not be hidden by a
    # `ValueError` while parsing the headers.
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def bad_proxy():
        conn, _ = listener.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(1024)
            conn.sendall(prefix + b" 200 Connection established\r\n\r\n")

    thread = Thread(target=bad_proxy, daemon=True)
    thread.start()
    try:
        with pytest.raises(ConnectionError, match=r"curl: \(8\) "):
            requests.get(
                "https://example.com/", proxy=f"http://127.0.0.1:{port}", timeout=5
            )
    finally:
        thread.join(5)
        listener.close()


def test_env_proxy_is_used_by_default(server, monkeypatch):
    monkeypatch.setenv("http_proxy", str(server.url))
    r = requests.Session().get(str(server.url))
    assert r.json() == {"Hello": "http_proxy!"}


def test_trust_env_false_ignores_env_proxy(server, monkeypatch):
    monkeypatch.setenv("http_proxy", str(server.url))
    r = requests.Session(trust_env=False).get(str(server.url))
    assert r.text == "Hello, world!"


def test_trust_env_false_ignores_env_no_proxy(server, monkeypatch):
    monkeypatch.setenv("no_proxy", server.url.host)
    s = requests.Session(proxy=str(server.url), trust_env=False)
    r = s.get(str(server.url))
    assert r.json() == {"Hello": "http_proxy!"}


def test_env_cacert_is_used_by_default(env_cacert, https_localhost_url):
    r = requests.Session().get(https_localhost_url)
    assert r.status_code == 200


def test_trust_env_false_ignores_env_cacert(env_cacert, https_localhost_url):
    with pytest.raises(CertificateVerifyError):
        requests.Session(trust_env=False).get(https_localhost_url)


def test_trust_env_false_keeps_verify_cacert(env_cacert, https_localhost_url):
    s = requests.Session(trust_env=False, verify=env_cacert)
    r = s.get(https_localhost_url)
    assert r.status_code == 200


def test_trust_env_false_keeps_curl_cacert(ca_cert_pem_file, https_localhost_url):
    curl = Curl(cacert=ca_cert_pem_file)
    with requests.Session(curl=curl, trust_env=False) as s:
        r = s.get(https_localhost_url)
    assert r.status_code == 200


# https://github.com/lexiforest/curl_cffi/issues/222
def test_closed_session_throws_error():
    with requests.Session() as s:
        pass

    with pytest.raises(SessionClosed):
        s.get("https://example.com")

    with pytest.raises(SessionClosed):
        s.post("https://example.com")

    with pytest.raises(SessionClosed):
        s.put("https://example.com")

    with pytest.raises(SessionClosed):
        s.delete("https://example.com")

    with pytest.raises(SessionClosed):
        s.options("https://example.com")

    with pytest.raises(SessionClosed):
        s.head("https://example.com")

    with pytest.raises(SessionClosed):
        s.patch("https://example.com")


def test_stream_iter_content(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/stream"))
        with s.stream("GET", url, params={"n": "20"}) as r:
            for chunk in r.iter_content():
                assert b"path" in chunk


def test_stream_response_pickle_raises(server):
    url = str(server.url.copy_with(path="/stream"))
    with (
        requests.Session() as session,
        session.stream("GET", url, params={"n": "1"}) as response,
        pytest.raises(TypeError, match="Streaming responses cannot be pickled"),
    ):
        pickle.dumps(response)


def test_stream_iter_content_break(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/stream"))
        with s.stream("GET", url, params={"n": "20"}) as r:
            for idx, chunk in enumerate(r.iter_content()):
                assert b"path" in chunk
                if idx == 3:
                    break
            assert r.status_code == 200


def test_stream_iter_lines(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/stream"))
        with s.stream("GET", url, params={"n": "20"}) as r:
            for chunk in r.iter_lines():
                data = json.loads(chunk)
                assert data["path"] == "/stream"


def test_stream_status_code(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/stream"))
        with s.stream("GET", url, params={"n": "20"}) as r:
            assert r.status_code == 200


def test_stream_empty_body(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/empty_body"))
        with s.stream("GET", url) as r:
            assert r.status_code == 200


@pytest.mark.parametrize("status", [404, 503])
def test_stream_http_error_closes_response(server, status):
    url = str(server.url.copy_with(path="/hang_after_chunk"))
    with requests.Session(raise_for_status=True) as s:
        with pytest.raises(HTTPError) as exc:
            s.get(url, params={"status": status}, stream=True)
        # Keep the exception alive: cleanup must not depend on its finalizer.
        response = exc.value.response
        try:
            assert response.status_code == status
            assert response._stream_closed
            assert response.curl._curl is None
        finally:
            response.close()


@pytest.mark.parametrize("buffer_chunks", [1, 16, 64])
def test_stream_reads_body_on_demand(server, buffer_chunks):
    # The transfer must stay in progress, without downloading ahead of the reader.
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/large"))
        with s.stream("GET", url, stream_buffer_chunks=buffer_chunks) as r:
            next(r.iter_content())
            time.sleep(0.5)
            assert 0 < r.curl.getinfo(CurlInfo.SIZE_DOWNLOAD_T) < 2 * 1024 * 1024


@pytest.mark.parametrize("buffer_chunks", [1, 16, 128])
def test_stream_buffer_preserves_body(server, buffer_chunks):
    expected = bytes(range(256)) * 4096 + b"\x00\x01\x02"
    url = str(server.url.copy_with(path="/download"))
    digest = sha256()
    size = 0
    with (
        requests.Session() as s,
        s.stream(
            "GET",
            url,
            params={"size": len(expected)},
            stream_buffer_chunks=buffer_chunks,
        ) as r,
    ):
        for chunk in r.iter_content():
            assert len(r._stream._chunks) <= buffer_chunks
            digest.update(chunk)
            size += len(chunk)
    assert size == len(expected)
    assert digest.digest() == sha256(expected).digest()


@pytest.mark.parametrize("buffer_chunks", [0, -1, 1.5, True, None])
def test_stream_buffer_rejects_invalid_limit(server, buffer_chunks):
    with requests.Session() as s:
        with pytest.raises(ValueError, match="stream_buffer_chunks"):
            s.get(str(server.url), stream=True, stream_buffer_chunks=buffer_chunks)
        assert s.get(str(server.url)).status_code == 200


def test_stream_close_from_another_thread(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/hang_after_chunk"))
        r = s.get(url, stream=True)
        chunks: list[bytes] = []
        reader = Thread(target=lambda: chunks.extend(r.iter_content()), daemon=True)
        reader.start()
        time.sleep(0.3)  # the reader is now blocked waiting for more data
        closer = Thread(target=r.close, daemon=True)
        closer.start()
        closer.join(timeout=1)
        reader.join(timeout=1)
        assert not closer.is_alive()
        assert not reader.is_alive()
        assert chunks == [b"first"]


# def test_stream_large_body(server):
#     with requests.Session() as s:
#         url = str(server.url.copy_with(path="/stream"))
#         with s.stream("GET", url, params={"n": "100000"}) as r:
#             for chunk in r.iter_lines():
#                 data = json.loads(chunk)
#                 assert data["path"] == "/stream"
#                 # print(data["path"])
#             assert r.status_code == 200


def test_stream_incomplete_read(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/incomplete_read"))
        with pytest.raises(requests.RequestsError) as e:  # noqa: SIM117
            with s.stream("GET", url) as r:
                for _ in r.iter_content():
                    continue
        assert e.value.code == CurlECode.PARTIAL_FILE


def test_stream_incomplete_read_without_close(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/incomplete_read"))
        with pytest.raises(requests.RequestsError) as e:
            r = s.get(url, stream=True)

            # The error will only be raised when you try to read it.
            for _ in r.iter_content():
                continue

        assert e.value.code == CurlECode.PARTIAL_FILE


def test_stream_redirect_loop(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/redirect_loop"))
        with pytest.raises(requests.RequestsError) as e:  # noqa: SIM117
            with s.stream("GET", url, max_redirects=2):
                pass
        assert isinstance(e.value, TooManyRedirects)
        assert e.value.code == CurlECode.TOO_MANY_REDIRECTS
        assert isinstance(e.value.response, Response)
        assert e.value.response.status_code == 301


def test_stream_redirect_loop_without_close(server):
    with requests.Session() as s:
        url = str(server.url.copy_with(path="/redirect_loop"))
        with pytest.raises(requests.RequestsError) as e:
            # if the error happens receiving header, it's raised right away
            s.get(url, max_redirects=2, stream=True)

        assert isinstance(e.value, TooManyRedirects)
        assert e.value.code == CurlECode.TOO_MANY_REDIRECTS
        assert isinstance(e.value.response, Response)
        assert e.value.response.status_code == 301


def test_stream_auto_close_plain(server):
    s = requests.Session()
    url = str(server.url.copy_with(path="/stream"))
    s.get(url, stream=True)
    url = str(server.url.copy_with(path="/"))
    s.get(url)


def test_stream_auto_close_with_content_errors(server):
    s = requests.Session()

    # Silently fails, since the content is not read at all.
    url = str(server.url.copy_with(path="/incomplete_read"))
    s.get(url, stream=True)

    url = str(server.url.copy_with(path="/"))
    s.get(url, stream=True)


def test_stream_auto_close_with_header_errors(server):
    s = requests.Session()

    url = str(server.url.copy_with(path="/redirect_loop"))
    with pytest.raises(requests.RequestsError) as e:
        s.get(url, max_redirects=2, stream=True)
    assert isinstance(e.value, TooManyRedirects)
    assert e.value.code == CurlECode.TOO_MANY_REDIRECTS
    assert isinstance(e.value.response, Response)
    assert e.value.response.status_code == 301

    url = str(server.url.copy_with(path="/"))
    s.get(url, stream=True)


def test_stream_options_persist(server):
    s = requests.Session()

    # set here instead of when requesting
    s.curl.setopt(CurlOpt.USERAGENT, b"foo/1.0")

    url = str(server.url.copy_with(path="/echo_headers"))
    r = s.get(url, stream=True)
    buffer = []
    for line in r.iter_lines():
        buffer.append(line)
    data = json.loads(b"".join(buffer))
    assert data["User-agent"][0] == "foo/1.0"


@pytest.mark.skip(reason="External url unstable")
def test_stream_close_early(server):
    s = requests.Session()
    # url = str(server.url.copy_with(path="/large"))
    # from http://xcal1.vodafone.co.uk/
    url = "http://212.183.159.230/200MB.zip"
    r = s.get(url, max_recv_speed=1024 * 1024, stream=True)
    start = time.time()
    for i, _ in enumerate(r.iter_content()):
        if i > 10:
            break
    r.close()
    end = time.time()
    assert end - start < 50


@pytest.mark.skip(reason="External url unstable")
def test_max_recv_speed(server):
    s = requests.Session()
    s.curl.setopt(CurlOpt.BUFFERSIZE, 1024 * 1024)
    url = str(server.url.copy_with(path="/large"))
    # from http://xcal1.vodafone.co.uk/
    url = "http://212.183.159.230/200MB.zip"
    start = time.time()
    r = s.get(url, max_recv_speed=10 * 1024 * 1024)  # noqa F841
    end = time.time()
    # assert len(r.content) == 20 * 1024 * 1024
    assert end - start > 10


def test_curl_infos(server):
    s = requests.Session(curl_infos=[CurlInfo.PRIMARY_IP, CurlInfo.PRIMARY_PORT])

    r = s.get(str(server.url))

    assert r.infos[CurlInfo.PRIMARY_IP] == b"127.0.0.1"  # pyright: ignore
    assert r.infos[CurlInfo.PRIMARY_PORT] == 8008


def test_response_ip_and_port(server):
    s = requests.Session()
    r = s.get(str(server.url))

    assert r.primary_ip == "127.0.0.1"
    assert r.primary_port == 8008
    assert r.local_ip == "127.0.0.1"
    assert r.local_port != 0


def test_http_version(server):
    r = requests.get(str(server.url), http_version="v1")
    assert r.status_code == 200


def test_session_auto_raise_for_status_enabled(server):
    """Test that Session automatically raises HTTPError for error status codes
    when raise_for_status=True"""
    s = requests.Session(raise_for_status=True)
    try:
        s.get(str(server.url.copy_with(path="/status/404")))
        raise AssertionError("Should have raised HTTPError for 404")
    except HTTPError as e:
        assert e.response.status_code == 404  # type: ignore


def test_session_auto_raise_for_status_disabled(server):
    """Test that Session does NOT raise HTTPError when raise_for_status=False
    (default)"""
    s = requests.Session(raise_for_status=False)
    r = s.get(str(server.url.copy_with(path="/status/404")))
    assert r.status_code == 404
    # Should not raise an exception


def test_failed_setup_does_not_leak_into_next_request(server):
    s = requests.Session(impersonate=None)
    url = str(server.url.copy_with(path="/echo_headers"))
    with pytest.raises(ImpersonateError):
        # raises after the request's auth and headers have been applied
        s.get(url, auth=("svc", "pw"), impersonate="chrome999")
    r = s.get(url)
    assert "Authorization" not in r.json()


class _RecordingCurl(Curl):
    def __init__(self):
        super().__init__()
        self.setopts: list[tuple[int, object]] = []

    def setopt(self, option, value):
        self.setopts.append((option, value))
        return super().setopt(option, value)

    def opts(self, option):
        return [value for opt, value in self.setopts if opt == option]


def _set_options(**kwargs):
    from curl_cffi.requests.utils import set_curl_options

    args: dict = {
        "params_list": [None, None],
        "headers_list": [None, None],
        "cookies_list": [None, None],
        "proxies_list": [None, None],
        "verify_list": [None, None],
        "proxy_verify_list": [None, None],
    }
    args.update(kwargs)
    c = _RecordingCurl()
    try:
        set_curl_options(c, "GET", "https://example.com/", **args)
    finally:
        c.close()
    return c


def test_verify_does_not_leak_into_the_proxy_trust_store():
    c = _set_options(verify_list=["dest.pem", None])
    assert c.opts(CurlOpt.CAINFO) == ["dest.pem"]
    assert c.opts(CurlOpt.PROXY_CAINFO) == []


def test_proxy_verify_sets_only_the_proxy_ca():
    c = _set_options(
        verify_list=["dest.pem", None], proxy_verify_list=[None, "proxy.pem"]
    )
    assert c.opts(CurlOpt.CAINFO) == ["dest.pem"]
    assert c.opts(CurlOpt.PROXY_CAINFO) == ["proxy.pem"]


def test_proxy_verify_false_disables_proxy_verification():
    c = _set_options(proxy_verify_list=[None, False])
    assert c.opts(CurlOpt.PROXY_SSL_VERIFYPEER) == [0]
    assert c.opts(CurlOpt.PROXY_SSL_VERIFYHOST) == [0]


def test_session_proxy_verify_is_used():
    curl = _RecordingCurl()
    s = requests.Session(curl=curl, verify="dest.pem", proxy_verify="proxy.pem")
    with pytest.raises(RequestException):
        s.get("http://127.0.0.1:1/")
    assert curl.opts(CurlOpt.CAINFO) == ["dest.pem"]
    assert curl.opts(CurlOpt.PROXY_CAINFO) == ["proxy.pem"]
