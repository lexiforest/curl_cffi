import asyncio
import json
import random
import sys

import pytest

from curl_cffi.requests import Response
from curl_cffi.requests import models


@pytest.fixture
def response():
    response = Response()
    response.content = json.dumps(
        {"data": {"users": [{"name": "Alice"}, {"name": "Bob"}]}}
    ).encode()
    return response


def test_json_path(response):
    assert response.json(path=".data.users") == response.json()["data"]["users"]


def test_json_path_first_match(response):
    assert response.json(path="$.data.users[*].name") == "Alice"


def test_json_path_default(response):
    default = []
    assert response.json(path=".missing", default=default) is default
    assert response.json(path=".missing") is None


@pytest.mark.parametrize("value", [None, []])
def test_json_path_falsey_value(value):
    response = Response()
    response.content = json.dumps({"value": value}).encode()
    assert response.json(path=".value", default="fallback") == value


@pytest.mark.parametrize("path", ["", "$.data["])
def test_json_path_invalid(response, path):
    with pytest.raises(ValueError):
        response.json(path=path, default=[])


def test_json_path_invalid_type(response):
    with pytest.raises(TypeError, match="path must be a string"):
        response.json(path=1)


def test_json_path_invalid_json(response):
    response.content = b"invalid json"
    with pytest.raises(ValueError):
        response.json(path=".data", default=[])


def test_json_path_optional_dependency(response, monkeypatch):
    monkeypatch.setitem(sys.modules, "jsonpath_ng.ext", None)
    assert response.json(default="unused")["data"]["users"][0]["name"] == "Alice"
    with pytest.raises(ImportError, match=r"curl_cffi\[extra\]"):
        response.json(path=".data", default=[])


def test_json_path_charset():
    response = Response()
    response.headers["Content-Type"] = "application/json; charset=gb2312"
    response.content = '{"name": "中文"}'.encode("gb2312")
    assert response.json(path=".name") == "中文"


def test_json_path_decoder_kwargs(monkeypatch):
    def loads(content):
        return json.loads(content)

    monkeypatch.setattr(models, "loads", loads)
    response = Response()
    response.content = b'{"value": 1.5}'
    assert response.json(path=".value", parse_float=str) == "1.5"
    assert response.json(parse_float=str) == {"value": "1.5"}


def _split_whole_body(body, delimiter):
    if not body:
        return []
    return body.split(delimiter) if delimiter else body.splitlines()


def _random_chunks(body, rng):
    chunks = []
    pos = 0
    while pos < len(body):
        size = rng.choice([0, 1, 1, 2, 3, 5, 8, 64])
        chunks.append(body[pos : pos + size])
        pos += size
    return chunks


def _streaming_response(chunks):
    response = Response()
    response.iter_content = lambda **kwargs: iter(chunks)

    async def aiter_content(**kwargs):
        for chunk in chunks:
            yield chunk

    response.aiter_content = aiter_content
    return response


async def _collect_async(response, delimiter):
    return [line async for line in response.aiter_lines(delimiter=delimiter)]


@pytest.mark.parametrize("delimiter", [None, b"\n", b",", b"\r\n", b"<->"])
def test_iter_lines_do_not_depend_on_chunks(delimiter):
    rng = random.Random(0)
    alphabet = b"ab\r\n,<->"
    for _ in range(300):
        body = bytes(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        expected = _split_whole_body(body, delimiter)
        chunks = _random_chunks(body, rng)
        response = _streaming_response(chunks)
        assert list(response.iter_lines(delimiter=delimiter)) == expected, chunks
        assert asyncio.run(_collect_async(response, delimiter)) == expected, chunks


@pytest.mark.parametrize(
    "chunks, delimiter, expected",
    [
        # "\r\n" split across chunks is one line break, not two.
        (
            [b"event: update\r", b"\ndata: 1\r\n\r\n"],
            None,
            [b"event: update", b"data: 1", b""],
        ),
        ([b"a\r", b"\n", b"\nb"], None, [b"a", b"", b"b"]),
        ([b"a\r", b"\r", b"b"], None, [b"a", b"", b"b"]),
        # A delimiter at the end of a chunk does not add an empty line.
        ([b"a,", b"b,", b"c"], b",", [b"a", b"b", b"c"]),
        ([b"a,b,"], b",", [b"a", b"b", b""]),
        # A multi-byte delimiter split across chunks.
        ([b"a\r", b"\nb"], b"\r\n", [b"a", b"b"]),
        ([b"a<", b"-", b">b"], b"<->", [b"a", b"b"]),
        ([], None, []),
        ([b"", b""], b",", []),
    ],
)
def test_iter_lines_chunk_boundaries(chunks, delimiter, expected):
    response = _streaming_response(chunks)
    assert list(response.iter_lines(delimiter=delimiter)) == expected


def test_iter_lines_long_line_in_small_chunks():
    line = b"x" * (1024 * 1024)
    body = b"data: " + line + b"\n\n" + b"tail"
    chunks = [body[i : i + 1024] for i in range(0, len(body), 1024)]
    response = _streaming_response(chunks)
    assert list(response.iter_lines()) == [b"data: " + line, b"", b"tail"]
