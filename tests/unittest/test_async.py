import pytest

from curl_cffi import AsyncCurl, Curl, CurlError, CurlMOpt, CurlOpt
from curl_cffi.aio import CURL_POLL_REMOVE, socket_function


async def test_init(server):
    ac = AsyncCurl()  # noqa F841


async def test_add_handle(server):
    ac = AsyncCurl()
    c = Curl()
    c.setopt(CurlOpt.URL, "http://example.com")
    c.setopt(CurlOpt.WRITEFUNCTION, lambda x: len(x))
    fut = ac.add_handle(c)
    await fut


async def test_add_handle_callback_exception(server):
    ac = AsyncCurl()
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())

    def write(data: bytes):
        raise ValueError("callback failed")

    c.setopt(CurlOpt.WRITEFUNCTION, write)
    with pytest.raises(ValueError, match="callback failed"):
        await ac.add_handle(c)
    await ac.close()


async def test_close_with_curl_closed_after_cancel(server):
    ac = AsyncCurl()
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())
    c.setopt(CurlOpt.WRITEFUNCTION, lambda x: len(x))
    fut = ac.add_handle(c)
    fut.cancel()
    c.close()
    await ac.close()


async def test_remove_handle_with_closed_curl(server):
    ac = AsyncCurl()
    c = Curl()
    c.setopt(CurlOpt.URL, str(server.url).encode())
    c.setopt(CurlOpt.WRITEFUNCTION, lambda x: len(x))
    fut = ac.add_handle(c)
    c.close()
    ac.remove_handle(c)
    assert fut.cancelled()
    assert c not in ac._curl2future
    await ac.close()


async def test_socket_action(server):
    ac = AsyncCurl()
    running = ac.socket_action(-1, 0)
    # assert running == 0
    c = Curl()
    c.setopt(CurlOpt.URL, "http://example.com")
    c.setopt(CurlOpt.WRITEFUNCTION, lambda x: len(x))
    fut = ac.add_handle(c)
    await fut
    running = ac.socket_action(-1, 0)  # noqa F841
    # assert running == 1


async def test_process_data(server): ...


async def test_multi_error_message_carries_the_libcurl_text():
    ac = AsyncCurl()
    with pytest.raises(CurlError, match=r"multi: \(1\) Invalid multi handle\. "):
        ac._check_error(1, "perform")
    await ac.close()


async def test_socket_callback_remove_untracked_socket():
    ac = AsyncCurl()
    try:
        for _ in range(2):
            assert (
                socket_function(None, 3116, CURL_POLL_REMOVE, ac._self_handle, None)
                == 0
            )
        assert not ac._sockfds
    finally:
        await ac.close()


async def test_setopt_passes_integer_options_by_value():
    # https://github.com/lexiforest/curl_cffi/issues/901
    # libcurl reads integer multi options with va_arg(param, long), so the
    # pointer to the value must be dereferenced before the call.
    ac = AsyncCurl()
    try:
        # libcurl rejects negative values with CURLM_BAD_FUNCTION_ARGUMENT (10)
        assert ac.setopt(CurlMOpt.MAX_TOTAL_CONNECTIONS, -1) == 10
        assert ac.setopt(CurlMOpt.MAX_HOST_CONNECTIONS, -1) == 10
        # valid values are accepted
        assert ac.setopt(CurlMOpt.MAX_TOTAL_CONNECTIONS, 5) == 0
        assert ac.setopt(CurlMOpt.MAXCONNECTS, 10) == 0
    finally:
        await ac.close()


class _DeadWaker:
    """A waker socket whose send always fails, like a reset Windows pair."""

    def __init__(self, exc):
        self.exc = exc

    def send(self, data):
        raise self.exc


def _selector_thread_with_waker(waker):
    from curl_cffi._asyncio_selector import SelectorThread

    thread = SelectorThread.__new__(SelectorThread)
    thread._closed = False
    thread._waker_w = waker
    return thread


def test_wake_selector_tolerates_reset_waker():
    # https://github.com/lexiforest/curl_cffi/issues/847
    # On Windows the waker is a loopback socketpair; when it is reset, send()
    # raises ConnectionResetError instead of BlockingIOError, and that used
    # to escape _wake_selector (and, via socket_function, the cffi callback).
    for exc in (
        ConnectionResetError(10054, "connection forcibly closed"),
        ConnectionAbortedError(10053, "connection aborted"),
        BlockingIOError(),
    ):
        thread = _selector_thread_with_waker(_DeadWaker(exc))
        thread._wake_selector()  # must not raise


def test_wake_selector_still_wakes_healthy_selector():
    sent = []

    class HealthyWaker:
        def send(self, data):
            sent.append(data)
            return len(data)

    thread = _selector_thread_with_waker(HealthyWaker())
    thread._wake_selector()
    assert sent == [b"a"]

    thread._closed = True
    thread._wake_selector()
    assert sent == [b"a"]
