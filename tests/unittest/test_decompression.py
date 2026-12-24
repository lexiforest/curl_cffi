from datetime import timedelta
import gzip
from io import BytesIO
from json import JSONDecodeError
import pickle
import zlib

import pytest

from curl_cffi import Decompressor, decompress, requests
from curl_cffi.requests.exceptions import ContentDecodingError, StreamConsumedError
from curl_cffi.utils import CurlCffiWarning


BODY = b'{"value":42}\n'
GZIP = gzip.compress(BODY, mtime=0)
# Fixed Brotli and Zstandard fixtures from curl-impersonate's decoder tests.
PLAIN = b"streaming response body." * 32
BR = bytes.fromhex("1bff0200c429471a500aadad259d9f8498525b5599bd2e38260a3a3f0d")
ZSTD = bytes.fromhex(
    "28b52ffd600002050100c073747265616d696e6720726573706f6e736520626f64792e"
    "010094db6a8e01"
)


@pytest.mark.parametrize(
    "encoding, encoded, expected",
    [
        ("gzip", GZIP, BODY),
        ("deflate", zlib.compress(BODY), BODY),
        ("raw-deflate", zlib.compress(BODY)[2:-4], BODY),
        ("deflate", zlib.compress(BODY)[2:-4], BODY),
        ("br", BR, PLAIN),
        ("zstd", ZSTD, PLAIN),
        ("identity", BODY, BODY),
        ("gzip, DEFLATE", zlib.compress(GZIP), BODY),
        ("gzip", GZIP * 2, BODY * 2),
        ("zstd", ZSTD * 2, PLAIN * 2),
    ],
)
def test_decompress(encoding, encoded, expected):
    assert decompress(encoded, encoding) == expected
    with Decompressor(encoding) as decoder:
        assert b"".join(decoder.decompress(bytes([b])) for b in encoded) == expected
        decoder.finish()
    with pytest.raises(ValueError, match="closed"):
        decoder.decompress(encoded)


def test_decompress_drains_output():
    data = b"x" * (1024 * 1024)
    assert decompress(gzip.compress(data), "gzip") == data


@pytest.mark.parametrize(
    "data, encoding",
    [
        (b"", "gzip"),
        (GZIP[:-1], "gzip"),
        (b"bad", "gzip"),
        (BR + b"x", "br"),
        (BODY, "unknown"),
        (ZSTD[:-1], "zstd"),
        (GZIP, "gzip," * 5 + "gzip"),
    ],
)
def test_decompress_errors(data, encoding):
    with pytest.raises(ContentDecodingError):
        decompress(data, encoding)


@pytest.fixture
def url(server):
    return str(server.url.copy_with(path="/gzip"))


def test_default_and_session_override(url):
    with requests.Session() as s:
        original = s.get(url)
        assert original.auto_decompress is True
        assert original.content == BODY
        with pytest.raises(ValueError, match="auto_decompress"):
            list(original.iter_raw())
        raw = s.get(url, auto_decompress=False)
        assert raw.auto_decompress is False
        assert raw.headers["x-accepted"] == original.headers["x-accepted"]
        assert raw.raw.read(2) + raw.raw.read() == GZIP
        with pytest.warns(CurlCffiWarning, match="chunk_size is ignored"):
            assert list(raw.iter_raw(5)) == [GZIP]
        assert decompress(raw.raw.getvalue(), raw.headers["Content-Encoding"]) == BODY
        assert raw.content == b""
        assert raw.text == ""
        with pytest.raises(JSONDecodeError):
            raw.json()
        assert s.get(url).content == BODY


def test_raw_without_encoding(server):
    url = str(server.url.copy_with(path="/echo_binary"))
    r = requests.post(url, content=GZIP, auto_decompress=False)
    assert r.content == b""
    assert r.raw.read() == GZIP


def test_raw_requires_explicit_decompression(url):
    r = requests.get(url + "/bad", auto_decompress=False)
    assert r.content == b""
    encoded = r.raw.read()
    assert encoded == GZIP[:-4]
    with pytest.raises(ContentDecodingError):
        decompress(encoded, "gzip")
    assert requests.head(url, auto_decompress=False).raw.read() == b""


def test_raw_pickle_and_cache(url, tmp_path):
    cache = requests.FileCacheBackend(expires=timedelta(seconds=60), path=tmp_path)
    with requests.Session(cache=cache) as s:
        assert s.get(url).content == BODY
        r = pickle.loads(pickle.dumps(s.get(url, auto_decompress=False)))
        assert r.raw.read() == GZIP
        assert r.content == b""


def test_raw_callback(url):
    buffer = BytesIO()
    r = requests.get(url, auto_decompress=False, content_callback=buffer.write)
    assert buffer.getvalue() == GZIP
    assert r.auto_decompress is False
    assert r.raw.read() == b""
    assert list(r.iter_raw()) == []


def test_raw_redirect_history(server):
    url = str(server.url.copy_with(path="/redirect_301"))
    r = requests.get(url, auto_decompress=False)
    assert r.history[0].auto_decompress is False
    assert r.history[0].raw.read() == b""


def test_raw_stream(url):
    with requests.Session(auto_decompress=False) as s:
        assert s.get(url, auto_decompress=True).content == BODY
        with s.stream("GET", url, auto_decompress=True) as r:
            assert r.auto_decompress is True
            with pytest.raises(ValueError, match="auto_decompress=False"):
                _ = r.raw
            with pytest.raises(ValueError, match="auto_decompress=False"):
                list(r.iter_raw())
            assert b"".join(r.iter_content()) == BODY
        with s.stream("GET", url) as r:
            assert r.auto_decompress is False
            assert r.content == b""
            assert r.text == ""
            with pytest.raises(ValueError, match="auto_decompress=False"):
                list(r.iter_content())
            with pytest.raises(ValueError, match="auto_decompress=False"):
                list(r.iter_lines())
            assert r.raw.read(2) + r.raw.read() == GZIP
            assert r.raw.read() == b""
            with pytest.raises(StreamConsumedError):
                list(r.iter_raw())
        with s.stream("GET", url) as r:
            with Decompressor("gzip") as decoder:
                assert b"".join(decoder.decompress(c) for c in r.iter_raw()) == BODY
                decoder.finish()
            assert r._stream_closed


async def test_async_raw_stream(url):
    async with requests.AsyncSession(auto_decompress=False, max_clients=1) as s:
        r = await s.get(url)
        assert r.content == b""
        assert r.raw.read() == GZIP
        async with s.stream("GET", url, auto_decompress=True) as r:
            assert r.auto_decompress is True
            with pytest.raises(ValueError, match="auto_decompress=False"):
                await anext(r.aiter_raw())
            assert await r.acontent() == BODY
        async with s.stream("GET", url) as r:
            assert r.auto_decompress is False
            assert r.content == b""
            assert r.text == ""
            with pytest.raises(ValueError, match="auto_decompress=False"):
                await anext(r.aiter_content())
            with pytest.raises(ValueError, match="auto_decompress=False"):
                await r.acontent()
            with pytest.raises(ValueError, match="auto_decompress=False"):
                await r.atext()
            with pytest.raises(ValueError, match="auto_decompress=False"):
                await anext(r.aiter_lines())
            assert await r.raw.read(3) + await r.raw.read() == GZIP
            assert await r.raw.read() == b""
        async with s.stream("GET", url) as r:
            with pytest.warns(CurlCffiWarning, match="chunk_size is ignored"):
                assert b"".join([c async for c in r.aiter_raw(2)]) == GZIP
            with pytest.raises(StreamConsumedError):
                await anext(r.aiter_raw())
        assert (await s.get(url, auto_decompress=True)).content == BODY
