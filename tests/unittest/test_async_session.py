import asyncio
import base64
import json
import pickle
import subprocess
import sys
import textwrap
from contextlib import closing, suppress
from hashlib import sha256
from unittest.mock import Mock
from uuid import uuid4

import pytest

from curl_cffi import AsyncCurl, Curl, CurlOpt, Headers
from curl_cffi.const import CurlECode, CurlInfo
from curl_cffi.curl import CURL_READFUNC_PAUSE, CURLPAUSE_SEND_CONT
from curl_cffi.requests import AsyncSession, RequestsError
from curl_cffi.requests.errors import SessionClosed
from curl_cffi.requests.exceptions import (
    CertificateVerifyError,
    ConnectionError,
    HTTPError,
    IncompleteRead,
    TooManyRedirects,
    UnrewindableBodyError,
)
from curl_cffi.requests.models import Response
from curl_cffi.requests.streams import _AsyncIterableReader


async def test_get(server):
    async with AsyncSession() as s:
        r = await s.get(str(server.url))
        assert r.status_code == 200


async def test_custom_async_curl_cacert_is_used_by_pooled_curl():
    acurl = AsyncCurl(cacert="custom-ca.pem")
    try:
        async with AsyncSession(async_curl=acurl) as s:
            curl = await s.pop_curl()
            try:
                assert curl._cacert == "custom-ca.pem"
            finally:
                s.push_curl(curl)
    finally:
        await acurl.close()


def test_create_session_out_of_async(server):
    s = AsyncSession()

    async def get():
        async with s:
            r = await s.get(str(server.url))
            assert r.status_code == 200

    # Leave pytest-asyncio's current loop intact so it can clean it up.
    with closing(asyncio.new_event_loop()) as loop:
        loop.run_until_complete(get())


async def test_post_dict(server):
    async with AsyncSession() as s:
        r = await s.post(
            str(server.url.copy_with(path="/echo_body")), data={"foo": "bar"}
        )
        assert r.status_code == 200
        assert r.content == b"foo=bar"


async def test_post_str(server):
    async with AsyncSession() as s:
        r = await s.post(
            str(server.url.copy_with(path="/echo_body")), data='{"foo": "bar"}'
        )
        assert r.status_code == 200
        assert r.content == b'{"foo": "bar"}'


async def test_post_json(server):
    async with AsyncSession() as s:
        r = await s.post(
            str(server.url.copy_with(path="/echo_body")), json={"foo": "bar"}
        )
        assert r.status_code == 200
        assert r.content == b'{"foo":"bar"}'


async def test_post_async_iterable_content(server):
    async def content():
        yield b"foo"
        await asyncio.sleep(0)
        yield b"x" * 200000
        await asyncio.sleep(0)
        yield b"bar"

    async with AsyncSession() as s:
        r = await s.post(
            str(server.url.copy_with(path="/echo_body")), content=content()
        )
    assert r.content == b"foo" + b"x" * 200000 + b"bar"


async def test_file_like_content_overrides_content_length(server, tmp_path):
    path = tmp_path / "body.bin"
    path.write_bytes(b"streamed-from-file")

    with path.open("rb") as f:
        async with AsyncSession() as s:
            r = await s.post(
                str(server.url.copy_with(path="/echo_body")),
                content=f,
                headers={"Content-Length": "1"},
            )

    assert r.request.headers["Content-Length"] == str(len(b"streamed-from-file"))
    assert r.content == b"streamed-from-file"


async def test_async_iterable_content_error_propagates(server):
    async def content():
        yield b"partial"
        raise ValueError("upload failed")

    async with AsyncSession() as s:
        with pytest.raises(ValueError, match="upload failed"):
            await s.post(
                str(server.url.copy_with(path="/echo_body")), content=content()
            )


async def test_async_iterable_content_is_closed_on_cancellation(server):
    started = asyncio.Event()
    closed = asyncio.Event()

    async def content():
        try:
            yield b"partial"
            started.set()
            while True:
                await asyncio.sleep(1)
                yield b"more"
        finally:
            closed.set()

    async with AsyncSession() as s:
        task = asyncio.create_task(
            s.post(str(server.url.copy_with(path="/echo_body")), content=content())
        )
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await asyncio.wait_for(closed.wait(), 1)


async def test_closing_paused_upload_does_not_resume():
    started = asyncio.Event()
    closed = asyncio.Event()

    async def content():
        try:
            started.set()
            await asyncio.Event().wait()
            yield b"unused"
        finally:
            await asyncio.sleep(0)
            closed.set()

    curl = Mock(spec=Curl)
    reader = _AsyncIterableReader(content(), curl)
    reader.start()
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert reader.read(1024) == CURL_READFUNC_PAUSE
        await reader.close()
        await reader.close()
        assert closed.is_set()
        curl.pause.assert_not_called()
    finally:
        await reader.close()


@pytest.mark.parametrize("fail", [False, True])
async def test_paused_upload_resumes_for_eof_or_producer_error(fail):
    finish = asyncio.Event()
    resumed = asyncio.Event()

    async def content():
        await finish.wait()
        if fail:
            raise ValueError("upload failed")
        return
        yield b"unused"

    curl = Mock(spec=Curl)
    curl.pause.side_effect = lambda action: resumed.set()
    reader = _AsyncIterableReader(content(), curl)
    reader.start()
    try:
        assert reader.read(1024) == CURL_READFUNC_PAUSE
        finish.set()
        await asyncio.wait_for(resumed.wait(), 1)
        curl.pause.assert_called_once_with(CURLPAUSE_SEND_CONT)
        if fail:
            with pytest.raises(ValueError, match="upload failed"):
                reader.read(1024)
        else:
            assert reader.read(1024) == b""
    finally:
        await reader.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("ending", ["reset", "drop", "cancel"])
async def test_early_http2_response_with_open_upload(server, stream, ending):
    # The response can end while the upload is paused waiting for more data.
    # Cleanup must preserve the transfer result and return the handle to the pool.
    def frame(kind, flags, stream_id, payload=b""):
        return (
            len(payload).to_bytes(3, "big")
            + bytes([kind, flags])
            + stream_id.to_bytes(4, "big")
            + payload
        )

    response_sent = asyncio.Event()
    upload_closed = asyncio.Event()
    connections = []

    async def respond(reader, writer):
        connections.append(asyncio.current_task())
        try:
            assert await reader.readexactly(24) == b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
            writer.write(frame(4, 0, 0))  # SETTINGS
            while True:
                header = await reader.readexactly(9)
                await reader.readexactly(int.from_bytes(header[:3], "big"))
                kind, flags = header[3:5]
                stream_id = int.from_bytes(header[5:], "big") & 0x7FFFFFFF
                if kind == 4 and not flags & 1:
                    writer.write(frame(4, 1, 0))  # SETTINGS ACK
                if kind == 0 and stream_id == 1:
                    break
            writer.write(frame(1, 4, 1, b"\x88"))  # HEADERS :status 200
            writer.write(frame(0, int(ending == "reset"), 1, b"hello"))
            if ending == "reset":
                writer.write(frame(3, 0, 1, b"\0\0\0\0"))  # RST_STREAM NO_ERROR
            await writer.drain()
            response_sent.set()
            if ending != "drop":
                await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    async def content():
        try:
            yield b"first"
            await asyncio.Event().wait()
        finally:
            upload_closed.set()

    http2_server = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = http2_server.sockets[0].getsockname()[1]
    try:
        async with AsyncSession(max_clients=1) as s:

            async def request():
                r = await s.post(
                    f"http://127.0.0.1:{port}/",
                    content=content(),
                    stream=stream,
                    http_version="v2_prior_knowledge",
                    timeout=5,
                )
                return await r.acontent() if stream else r.content

            task = asyncio.create_task(request())
            try:
                if ending == "cancel":
                    await asyncio.wait_for(response_sent.wait(), 5)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif ending == "drop":
                    # Closing the peer can report EOF or a TCP reset on Windows.
                    with pytest.raises((IncompleteRead, ConnectionError)) as exc:
                        await asyncio.wait_for(task, 5)
                    assert (type(exc.value), exc.value.code) in (
                        (IncompleteRead, CurlECode.PARTIAL_FILE),
                        (ConnectionError, CurlECode.RECV_ERROR),
                    )
                else:
                    assert await asyncio.wait_for(task, 5) == b"hello"
                assert upload_closed.is_set()
                assert s.pool.qsize() == 1
                r = await asyncio.wait_for(s.get(str(server.url)), 5)
                assert r.status_code == 200
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
    finally:
        http2_server.close()
        await http2_server.wait_closed()
        for connection in connections:
            if not connection.done():
                connection.cancel()
        for connection in connections:
            with suppress(asyncio.CancelledError):
                await connection


@pytest.mark.parametrize("stream", [False, True])
async def test_upload_cleanup_error_releases_handle(server, monkeypatch, stream):
    close = _AsyncIterableReader.close

    async def failing_close(reader):
        await close(reader)
        raise ValueError("cleanup failed")

    monkeypatch.setattr(_AsyncIterableReader, "close", failing_close)

    async def content():
        yield b"body"

    async with AsyncSession(max_clients=1) as s:
        with pytest.raises(ValueError, match="cleanup failed"):
            r = await s.post(
                str(server.url.copy_with(path="/echo_body")),
                content=content(),
                stream=stream,
            )
            if stream:
                await r.acontent()
        assert s.pool.qsize() == 1
        r = await asyncio.wait_for(s.get(str(server.url)), 5)
        assert r.status_code == 200


def test_cancel_mid_body_with_debug_does_not_abort(server):
    # Cancelling a request whose body is still transferring removes a running
    # handle, and libcurl calls the debug callback while doing so. The callback's
    # handle must still be alive then, or cffi aborts the interpreter, which is
    # why this runs in a subprocess.
    url = str(server.url.copy_with(path="/hang_after_chunk"))
    code = textwrap.dedent(
        f"""
        import asyncio
        from contextlib import suppress
        from curl_cffi.requests import AsyncSession

        async def main():
            async with AsyncSession(debug=True) as s:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(s.get({url!r}), 0.5)
            print("survived")

        asyncio.run(main())
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip() == "survived"


async def test_one_shot_async_content_is_not_retried(server):
    async def content():
        yield b"important-body"

    url = server.url.copy_with(path="/retry_body", query=f"key={uuid4().hex}".encode())
    async with AsyncSession(retry=1, raise_for_status=True) as s:
        with pytest.raises(UnrewindableBodyError):
            await s.post(str(url), content=content())


async def test_put_json(server):
    async with AsyncSession() as s:
        r = await s.put(
            str(server.url.copy_with(path="/echo_body")), json={"foo": "bar"}
        )
        assert r.status_code == 200
        assert r.content == b'{"foo":"bar"}'


async def test_delete(server):
    async with AsyncSession() as s:
        r = await s.delete(str(server.url.copy_with(path="/echo_body")))
        assert r.status_code == 200


async def test_options(server):
    async with AsyncSession() as s:
        r = await s.options(str(server.url.copy_with(path="/echo_body")))
        assert r.status_code == 200


async def test_base_url(server):
    async with AsyncSession(
        base_url=str(server.url.copy_with(path="/a/b", params={"foo": "bar"}))
    ) as s:
        # target path is empty
        r = await s.get("")
        assert r.url == s.base_url

        # target path only has params
        r = await s.get("", params={"hello": "world"})
        assert r.url == str(
            server.url.copy_with(path="/a/b", params={"hello": "world"})
        )

        # target path is a relative path without starting /
        r = await s.get("x")
        assert r.url == str(server.url.copy_with(path="/a/x"))
        r = await s.get("x", params={"hello": "world"})
        assert r.url == str(
            server.url.copy_with(path="/a/x", params={"hello": "world"})
        )

        # target path is a relative path with starting /
        r = await s.get("/x")
        assert r.url == str(server.url.copy_with(path="/x"))
        r = await s.get("/x", params={"hello": "world"})
        assert r.url == str(server.url.copy_with(path="/x", params={"hello": "world"}))

        # target path is an absolute url
        r = await s.get(str(server.url.copy_with(path="/x/y")))
        assert r.url == str(server.url.copy_with(path="/x/y"))


async def test_params(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/echo_params")), params={"foo": "bar"}
        )
        assert r.status_code == 200
        assert r.content == b'{"params": {"foo": ["bar"]}}'


async def test_update_params(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/echo_params", query=b"foo=z")),
            params={"foo": "bar"},
        )
        assert r.status_code == 200
        assert r.content == b'{"params": {"foo": ["bar"]}}'


async def test_headers(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/echo_headers")), headers={"foo": "bar"}
        )
        headers = r.json()
        assert headers["Foo"][0] == "bar"


async def test_headers_encoding_is_preserved(server):
    async with AsyncSession() as s:
        r = await s.get(str(server.url), headers=Headers(encoding="utf-8"))
        assert r.status_code == 200
        assert r.request is not None
        assert r.request.headers.encoding == "utf-8"


async def test_cookies(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/echo_cookies")),
            cookies={"foo": "bar", "hello": "world"},
        )
        cookies = r.json()
        assert cookies["foo"] == "bar"


async def test_auth(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/echo_headers")), auth=("foo", "bar")
        )
        assert r.status_code == 200
        assert (
            r.json()["Authorization"][0]
            == f"Basic {base64.b64encode(b'foo:bar').decode()}"
        )


async def test_timeout(server):
    with pytest.raises(RequestsError):
        async with AsyncSession() as s:
            await s.get(str(server.url.copy_with(path="/slow_response")), timeout=0.1)


async def test_not_follow_redirects(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/redirect_301")), allow_redirects=False
        )
        assert r.status_code == 301
        assert r.redirect_count == 0
        assert r.history == []
        assert r.content == b"Redirecting..."


async def test_follow_redirects(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/redirect_301"))
        r = await s.get(url, allow_redirects=True)
        assert r.status_code == 200
        assert r.redirect_count == 1
        assert len(r.history) == 1
        assert isinstance(r.history[0], Response)
        assert r.history[0].url == url
        assert r.history[0].status_code == 301
        assert r.history[0].headers["location"] == "/"


async def test_too_many_redirects(server):
    async with AsyncSession() as s:
        with pytest.raises(RequestsError) as e:
            await s.get(
                str(server.url.copy_with(path="/redirect_loop")), max_redirects=2
            )
    assert isinstance(e.value, TooManyRedirects)
    assert e.value.code == CurlECode.TOO_MANY_REDIRECTS
    assert isinstance(e.value.response, Response)
    assert e.value.response.status_code == 301
    assert len(e.value.response.history) == 2


async def test_verify(https_server):
    async with AsyncSession() as s:
        with pytest.raises(CertificateVerifyError) as exc_info:
            await s.get(str(https_server.url), verify=True)
    assert exc_info.value.code == CurlECode.PEER_FAILED_VERIFICATION


async def test_verify_false(https_server):
    async with AsyncSession() as s:
        r = await s.get(str(https_server.url), verify=False)
        assert r.status_code == 200


async def test_referer(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/echo_headers")),
            referer="http://example.com",
        )
        headers = r.json()
        assert headers["Referer"][0] == "http://example.com"


#######################################################################################
# testing response
#######################################################################################


async def test_redirect_url(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/redirect_301")), allow_redirects=True
        )
        assert r.url == str(server.url.copy_with(path="/"))


async def test_response_headers(server):
    async with AsyncSession() as s:
        r = await s.get(str(server.url.copy_with(path="/set_headers")))
        assert r.headers.get_list("x-test") == ["test", "test2"]


async def test_response_cookies(server):
    async with AsyncSession() as s:
        r = await s.get(str(server.url.copy_with(path="/set_cookies")))
        print(r.cookies)
        assert r.cookies["foo"] == "bar"


async def test_elapsed(server):
    async with AsyncSession() as s:
        r = await s.get(str(server.url.copy_with(path="/slow_response")))
        assert r.elapsed.total_seconds() > 0.1


async def test_reason(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/redirect_301")), allow_redirects=False
        )
        assert r.reason == "Moved Permanently"
        r = await s.get(
            str(server.url.copy_with(path="/redirect_301")), allow_redirects=True
        )
        assert r.status_code == 200
        assert r.reason == "OK"


#######################################################################################
# testing session
#######################################################################################


async def test_session_update_parms(server):
    async with AsyncSession(params={"old": "day"}) as s:
        r = await s.get(
            str(server.url.copy_with(path="/echo_params")), params={"foo": "bar"}
        )
        assert r.content == b'{"params": {"old": ["day"], "foo": ["bar"]}}'


async def test_session_preset_cookies(server):
    async with AsyncSession(cookies={"foo": "bar"}) as s:
        # send requests with other cookies
        r = await s.get(
            str(server.url.copy_with(path="/echo_cookies")), cookies={"hello": "world"}
        )
        cookies = r.json()
        # old cookies should be persisted
        assert cookies["foo"] == "bar"
        # new cookies should be added
        assert cookies["hello"] == "world"


async def test_session_cookies(server):
    async with AsyncSession() as s:
        # let the server set cookies
        r = await s.get(str(server.url.copy_with(path="/set_cookies")))
        assert s.cookies["foo"] == "bar"
        # send requests with other cookies
        r = await s.get(
            str(server.url.copy_with(path="/echo_cookies")), cookies={"hello": "world"}
        )
        cookies = r.json()
        # old cookies should be persisted
        assert cookies["foo"] == "bar"
        # new cookies should be added
        assert cookies["hello"] == "world"


# https://github.com/lexiforest/curl_cffi/issues/16
async def test_session_with_headers(server):
    async with AsyncSession() as s:
        r = await s.get(str(server.url), headers={"Foo": "bar"})
        r = await s.get(str(server.url), headers={"Foo": "baz"})
        assert r.status_code == 200


async def test_session_too_many_headers(server):
    async with AsyncSession() as s:
        r = await s.get(
            str(server.url.copy_with(path="/echo_headers")), headers={"Foo": "1"}
        )
        r = await s.get(
            str(server.url.copy_with(path="/echo_headers")), headers={"Foo": "2"}
        )
        headers = r.json()
        assert len(headers["Foo"]) == 1
        assert headers["Foo"][0] == "2"


# https://github.com/lexiforest/curl_cffi/issues/222
async def test_closed_session_throws_error():
    async with AsyncSession() as s:
        pass

    with pytest.raises(SessionClosed):
        await s.get("https://example.com")

    with pytest.raises(SessionClosed):
        await s.post("https://example.com")

    with pytest.raises(SessionClosed):
        await s.put("https://example.com")

    with pytest.raises(SessionClosed):
        await s.delete("https://example.com")

    with pytest.raises(SessionClosed):
        await s.options("https://example.com")

    with pytest.raises(SessionClosed):
        await s.head("https://example.com")

    with pytest.raises(SessionClosed):
        await s.patch("https://example.com")

    with pytest.raises(SessionClosed):
        await s.ws_connect("wss://example.com")


# https://github.com/lexiforest/curl_cffi/issues/39
async def test_post_body_cleaned(server):
    async with AsyncSession() as s:
        # POST with body
        r = await s.post(str(server.url), json={"foo": "bar"})
        # GET request with echo_body
        r = await s.get(str(server.url.copy_with(path="/echo_body")))
        # ensure body is empty
        assert r.content == b""


@pytest.mark.skip(reason="No longer needed")
async def test_timers_leak(server):
    async with AsyncSession() as sess:
        for _ in range(3):
            with suppress(Exception):
                await sess.get(
                    str(server.url.copy_with(path="/slow_response")), timeout=0.1
                )
        await asyncio.sleep(0.2)


#######################################################################################
# async parallel
#######################################################################################


async def test_parallel(server):
    async with AsyncSession() as s:
        rs = [
            s.get(
                str(server.url.copy_with(path="/echo_headers")), headers={"Foo": f"{i}"}
            )
            for i in range(8)
        ]
        tasks = [asyncio.create_task(r) for r in rs]
        rs = await asyncio.gather(*tasks)
        for idx, r in enumerate(rs):
            assert r.status_code == 200
            assert r.json()["Foo"][0] == str(idx)


async def test_high_parallel(server):
    async with AsyncSession() as s:
        rs = [
            s.get(
                str(server.url.copy_with(path="/echo_headers")), headers={"Foo": f"{i}"}
            )
            for i in range(10240)
        ]
        tasks = [asyncio.create_task(r) for r in rs]
        rs = await asyncio.gather(*tasks)
        for idx, r in enumerate(rs):
            assert r.status_code == 200
            assert r.json()["Foo"][0] == str(idx)


async def test_stream_iter_content(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/stream"))
        async with s.stream("GET", url, params={"n": "20"}) as r:
            async for chunk in r.aiter_content():
                assert b"path" in chunk


async def test_stream_response_pickle_raises(server):
    url = str(server.url.copy_with(path="/stream"))
    async with (
        AsyncSession() as session,
        session.stream("GET", url, params={"n": "1"}) as response,
    ):
        with pytest.raises(TypeError, match="Streaming responses cannot be pickled"):
            pickle.dumps(response)


async def test_stream_iter_content_break(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/stream"))
        async with s.stream("GET", url, params={"n": "20"}) as r:
            idx = 0
            async for chunk in r.aiter_content():
                idx += 1
                assert b"path" in chunk
                if idx == 3:
                    break
            assert r.status_code == 200


async def test_stream_iter_lines(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/stream"))
        async with s.stream("GET", url, params={"n": "20"}) as r:
            async for chunk in r.aiter_lines():
                data = json.loads(chunk)
                assert data["path"] == "/stream"


async def test_stream_status_code(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/stream"))
        async with s.stream("GET", url, params={"n": "20"}) as r:
            assert r.status_code == 200


async def test_stream_empty_body(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/empty_body"))
        async with s.stream("GET", url) as r:
            assert r.status_code == 200


@pytest.mark.parametrize("status", [404, 503])
@pytest.mark.parametrize("retry", [0, 1])
async def test_stream_http_error_releases_pool_slot(server, status, retry):
    url = str(server.url.copy_with(path="/hang_after_chunk"))
    async with AsyncSession(max_clients=1, raise_for_status=True, retry=retry) as s:
        with pytest.raises(HTTPError) as exc:
            await asyncio.wait_for(
                s.get(url, params={"status": status}, stream=True), timeout=2
            )
        response = exc.value.response
        try:
            assert response.status_code == status
            assert response._stream_closed
            assert s.pool.qsize() == 1
            # Retaining the error response must not prevent another request.
            r = await asyncio.wait_for(s.get(str(server.url)), timeout=2)
            assert r.status_code == 200
        finally:
            await response.aclose()


@pytest.mark.parametrize("buffer_chunks", [1, 16, 64])
async def test_stream_reads_body_on_demand(server, buffer_chunks):
    # The transfer must stay in progress, without downloading ahead of the reader.
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/large"))
        async with s.stream("GET", url, stream_buffer_chunks=buffer_chunks) as r:
            await anext(r.aiter_content())
            await asyncio.sleep(0.5)
            assert 0 < r.curl.getinfo(CurlInfo.SIZE_DOWNLOAD_T) < 2 * 1024 * 1024


@pytest.mark.parametrize("buffer_chunks", [1, 16, 128])
async def test_stream_buffer_preserves_body(server, buffer_chunks):
    expected = bytes(range(256)) * 4096 + b"\x00\x01\x02"
    url = str(server.url.copy_with(path="/download"))
    digest = sha256()
    size = 0
    async with AsyncSession(max_clients=1) as s:
        async with s.stream(
            "GET",
            url,
            params={"size": len(expected)},
            stream_buffer_chunks=buffer_chunks,
        ) as r:
            async for chunk in r.aiter_content():
                assert len(r._stream._chunks) <= buffer_chunks
                digest.update(chunk)
                size += len(chunk)
        assert s.pool.qsize() == 1
    assert size == len(expected)
    assert digest.digest() == sha256(expected).digest()


@pytest.mark.parametrize("buffer_chunks", [0, -1, 1.5, True, None])
async def test_stream_buffer_rejects_invalid_limit(server, buffer_chunks):
    async with AsyncSession(max_clients=1) as s:
        with pytest.raises(ValueError, match="stream_buffer_chunks"):
            await s.get(
                str(server.url), stream=True, stream_buffer_chunks=buffer_chunks
            )
        assert s.pool.qsize() == 1
        r = await asyncio.wait_for(s.get(str(server.url)), timeout=2)
        assert r.status_code == 200


async def test_stream_close_while_waiting_for_data(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/hang_after_chunk"))
        r = await s.get(url, stream=True)
        assert await anext(r.aiter_content()) == b"first"
        await asyncio.wait_for(r.aclose(), timeout=1)
        r = await s.get(str(server.url))
        assert r.status_code == 200


async def test_stream_outliving_its_session(server):
    url = str(server.url.copy_with(path="/large"))
    async with AsyncSession() as s:
        r = await s.get(url, stream=True)
    await asyncio.sleep(0)
    async for _ in r.aiter_content():
        pass
    await r.aclose()


async def test_stream_incomplete_read(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/incomplete_read"))
        with pytest.raises(RequestsError) as e:  # noqa: SIM117
            async with s.stream("GET", url) as r:
                async for _ in r.aiter_content():
                    continue
        assert e.value.code == CurlECode.PARTIAL_FILE


async def test_stream_incomplete_read_without_close(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/incomplete_read"))
        with pytest.raises(RequestsError) as e:
            r = await s.get(url, stream=True)

            # The error will only be raised when you try to read it.
            async for _ in r.aiter_content():
                continue

        assert e.value.code == CurlECode.PARTIAL_FILE


async def test_stream_redirect_loop(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/redirect_loop"))
        with pytest.raises(RequestsError) as e:  # noqa: SIM117
            async with s.stream("GET", url, max_redirects=2):
                pass
        assert isinstance(e.value, TooManyRedirects)
        assert e.value.code == CurlECode.TOO_MANY_REDIRECTS
        assert isinstance(e.value.response, Response)
        assert e.value.response.status_code == 301


async def test_stream_redirect_loop_without_close(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/redirect_loop"))
        with pytest.raises(RequestsError) as e:
            await s.get(url, max_redirects=2, stream=True)
        assert isinstance(e.value, TooManyRedirects)
        assert e.value.code == CurlECode.TOO_MANY_REDIRECTS
        assert isinstance(e.value.response, Response)
        assert e.value.response.status_code == 301

        r = await s.get(str(server.url))
        assert r.status_code == 200


async def test_stream_unconsumed_response_releases_handle(server):
    async with AsyncSession(max_clients=1) as s:
        url = str(server.url.copy_with(path="/stream"))
        await s.get(url, params={"n": "20"}, stream=True)

        r = await s.get(str(server.url))
        assert r.status_code == 200


async def test_stream_unconsumed_error_releases_handle(server):
    async with AsyncSession(max_clients=1) as s:
        url = str(server.url.copy_with(path="/incomplete_read"))
        await s.get(url, stream=True)

        r = await s.get(str(server.url))
        assert r.status_code == 200


async def test_stream_session_curl_options(server):
    async with AsyncSession(
        curl_options={CurlOpt.USERAGENT: "foo/1.0"},
    ) as s:
        url = str(server.url.copy_with(path="/echo_headers"))
        async with s.stream("GET", url) as r:
            data = json.loads(await r.acontent())

        assert data["User-agent"][0] == "foo/1.0"


async def test_stream_atext(server):
    async with AsyncSession() as s:
        url = str(server.url.copy_with(path="/stream"))
        async with s.stream("GET", url, params={"n": "20"}) as r:
            text = await r.atext()
            chunks = text.split("\n")
            assert len(chunks) == 20


async def test_async_session_auto_raise_for_status_enabled(server):
    """Test that AsyncSession automatically raises HTTPError for error status codes
    when raise_for_status=True"""
    from curl_cffi.requests.exceptions import HTTPError

    async with AsyncSession(raise_for_status=True) as s:
        try:
            await s.get(str(server.url.copy_with(path="/status/404")))
            raise AssertionError("Should have raised HTTPError for 404")
        except HTTPError as e:
            assert e.response.status_code == 404  # type: ignore


async def test_async_session_auto_raise_for_status_disabled(server):
    """Test that AsyncSession does NOT raise HTTPError when raise_for_status=False
    (default)"""
    async with AsyncSession(raise_for_status=False) as s:
        r = await s.get(str(server.url.copy_with(path="/status/404")))
        assert r.status_code == 404
        # Should not raise an exception


async def test_shared_async_curl_not_closed_by_session(server):
    pool = AsyncCurl()

    s1 = AsyncSession(async_curl=pool)
    r1 = await s1.get(str(server.url))
    assert r1.status_code == 200
    await s1.close()

    s2 = AsyncSession(async_curl=pool)
    r2 = await s2.get(str(server.url))
    assert r2.status_code == 200
    await s2.close()

    await pool.close()


async def test_dropped_http2_connection_error_names_the_failure():
    preface = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

    async def drop(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        await reader.readexactly(len(preface))
        await asyncio.sleep(0.05)  # let the client send SETTINGS and HEADERS
        writer.transport.abort()

    server = await asyncio.start_server(drop, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with AsyncSession() as s:
            with pytest.raises(HTTPError, match=r"curl: \(16\) Error in the HTTP2 "):
                await s.get(
                    f"http://127.0.0.1:{port}/",
                    http_version="v2_prior_knowledge",
                    timeout=5,
                )
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize("prefix", [b"TTP/1.1", b"TP/1.1", b"INVALID"])
async def test_malformed_proxy_status_line_raises_curl_error(prefix):
    # Some proxies answer CONNECT with a broken status line, e.g. missing the
    # leading `H`. curl rejects it, and that error must not be hidden by a
    # `ValueError` while parsing the headers.
    async def bad_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(prefix + b" 200 Connection established\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(bad_proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with AsyncSession() as s:
            with pytest.raises(ConnectionError, match=r"curl: \(8\) "):
                await s.get(
                    "https://example.com/",
                    proxy=f"http://127.0.0.1:{port}",
                    timeout=5,
                )
    finally:
        server.close()
        await server.wait_closed()


async def test_trust_env_false_ignores_env_proxy(server, monkeypatch):
    monkeypatch.setenv("http_proxy", str(server.url))
    async with AsyncSession(trust_env=False) as s:
        r = await s.get(str(server.url))
        assert r.text == "Hello, world!"
