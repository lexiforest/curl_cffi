Advanced Topics
**************

DNS servers
===========

Use ``dns`` to select a DNS server or a list of servers instead of the system
resolver. This requires libcurl to be built with c-ares; it is unavailable in
builds that use a threaded or system resolver. ``AsyncSession`` accepts the same
session-level and request-level ``dns`` option.

.. code-block:: python

    from curl_cffi import Session

    with Session(dns=["8.8.8.8", "8.8.4.4"]) as session:
        response = session.get("https://example.com")
        response = session.get("https://example.com", dns="1.1.1.1")

An empty string or list uses the system resolver. Server addresses may include a port,
for example ``"8.8.8.8:5353"``.

This option can boost your performance, according to some users who have already used
this before.

Proxies
=======

You can use the ``proxy`` parameter:

.. code-block:: python

    import curl_cffi

    curl_cffi.get(url, proxy="http://user:pass@example.com:3128")

You can also use the ``http_proxy``, ``https_proxy``, and ``ws_proxy``, ``wss_proxy``
environment variables, respectively.

For HTTP requests, set ``trust_env=False`` on ``Session`` or ``AsyncSession``
to ignore proxy environment variables:

.. code-block:: python

    from curl_cffi import Session

    with Session(trust_env=False) as session:
        response = session.get("https://example.com")

Explicit ``proxy=`` and ``proxies=`` settings still apply. With
``trust_env=False``, ``no_proxy`` also cannot bypass an explicit proxy.

``trust_env=False`` also ignores ``SSL_CERT_FILE``, ``CURL_CA_BUNDLE`` and
``REQUESTS_CA_BUNDLE`` for the default CA bundle. CA bundles passed explicitly
with ``verify=`` or ``Curl(cacert=...)`` still apply.

.. warning::

   For beginners, a very common mistake is to add ``https://`` prefix to the ``https`` proxy.

   For explanation of differences between ``http_proxy`` and ``https_proxy``, please see
   `#6 <https://github.com/lexiforest/curl_cffi/issues/6>`_.

For compatibility with ``requests``, we also support using dicts.

.. code-block:: python

    import curl_cffi

    proxies = {
        "http": "http://localhost:3128",
        "https": "http://localhost:3128"
    }
    curl_cffi.get(url, proxies=proxies)


.. note::

   Prefer the single `proxy` parameter, unless you do have different proxies for http and https

HTTP/3 over proxies
-------------------

With ``http_version="v3"`` or ``"v3only"``, a ``socks5://`` proxy carries QUIC via UDP
ASSOCIATE, and an ``https://`` proxy via MASQUE CONNECT-UDP.

To talk HTTP/3 to the proxy itself, set its type to ``CurlProxyType.HTTPS3``:

.. code-block:: python

    import curl_cffi
    from curl_cffi import CurlOpt, CurlProxyType

    curl_cffi.get(
        url,
        proxy="https://proxy.example.com:443",
        http_version="v3only",
        curl_options={CurlOpt.PROXYTYPE: CurlProxyType.HTTPS3},
    )


Building requests
=================

``build_request`` returns the ``Request`` a session would send, with the session
params, base url and headers merged in. Inspect or modify it, then pass it to ``send``:

.. code-block:: python

    from curl_cffi import Session

    with Session(headers={"User-Agent": "curl_cffi"}) as s:
        req = s.build_request("GET", "https://example.com", json={"hello": "world"})
        req.headers["User-Agent"] = "my_web_crawler/0.1"
        req.method = "POST"
        r = s.send(req, impersonate="chrome")

``send`` does not merge the session params and headers again, nor quote the url again,
so the request is sent as is. Cookies and the other options still apply. Headers that
libcurl adds when sending, like the browser headers of ``impersonate``,
``Content-Length`` or the ``Content-Type`` of form values, aren't part of the
``Request``. ``AsyncSession`` provides the same methods, with ``send`` being a
coroutine.

Response cache
==============

``Session`` can cache successful responses on disk. This is especially useful for
tests and local mocks: the first request records a real response, and later
requests with the same method, URL and request body are served from the cache.

The simplest form is to pass a number of seconds or a ``timedelta``:

.. code-block:: python

    from datetime import timedelta
    from curl_cffi import Session

    with Session(cache=timedelta(minutes=10)) as s:
        first = s.get("https://example.com/api/users")
        second = s.get("https://example.com/api/users")  # served from cache

By default, cached files are stored in a ``curl_cffi_cache`` directory under the
system temporary directory. Use ``FileCacheBackend`` when you want a stable cache
directory, for example inside a test fixture:

.. code-block:: python

    from datetime import timedelta
    from curl_cffi import FileCacheBackend, Session

    cache = FileCacheBackend(
        path="tests/.cache/http",
        expires=timedelta(hours=1),
    )

    with Session(cache=cache) as s:
        response = s.get("https://api.example.test/items")

Only successful responses are stored by default. Cached responses preserve the
response body, status code, headers, cookies and common curl metadata. On a cache
hit, response cookies are also merged into the session cookie jar, matching normal
``Session`` behavior.

Ignoring query parameters
-------------------------

You can ignore volatile query parameters when building cache keys. This is useful
for analytics, cache-busting or nonce parameters that should not create separate
cache entries.

.. code-block:: python

    from datetime import timedelta
    from curl_cffi import FileCacheBackend, Session

    cache = FileCacheBackend(
        expires=timedelta(minutes=10),
        ignored=["utm_source", "cache_buster"],
    )

    with Session(cache=cache) as s:
        s.get("https://example.com/items?item=1&utm_source=a")
        s.get("https://example.com/items?item=1&utm_source=b")  # same cache entry


Clearing cache files
--------------------

Call ``clear`` to remove cache entries managed by that backend:

.. code-block:: python

    cache.clear()

``FileCacheBackend.clear`` only removes cache-looking files from its own cache
directory.

When the session creates the backend from a duration, access it through the
read-only ``cache_backend`` property:

.. code-block:: python

    from curl_cffi import Session

    with Session(cache=600) as session:
        response = session.get("https://example.com")
        session.cache_backend.clear()

``cache_backend`` is ``None`` when response caching is disabled. This cache stores
HTTP responses; ``CurlShare`` shares DNS and TLS session data separately.


Custom backends
---------------

To store responses somewhere other than the filesystem, subclass
``CacheBackend`` and implement the storage methods:

.. code-block:: python

    from datetime import timedelta
    from curl_cffi import CacheBackend, Session

    class DictCache(CacheBackend):
        def __init__(self):
            super().__init__(expires=timedelta(minutes=10))
            self.data = {}

        def _read_payload(self, key):
            return self.data.get(key)

        def _write_payload(self, key, payload):
            self.data[key] = payload

        def _delete_payload(self, key):
            self.data.pop(key, None)

        def clear(self):
            self.data.clear()

    with Session(cache=DictCache()) as s:
        response = s.get("https://example.com/api")


Limitations
-----------

- The built-in cache currently works with synchronous ``Session`` only.
  ``AsyncSession`` rejects the ``cache`` option because the backend API is
  blocking.
- Streamed responses and requests using ``content_callback`` are not cached.
- The default key uses request method, normalized URL and request body. Be careful
  with authenticated or cookie-specific responses; use a custom backend or a
  separate cache directory when different users may receive different content for
  the same URL.


Low-level curl API
=========

Although we provide an easy to use ``requests``-like API, sometimes, you may prefer to use the ``curl``-like API.

The curl API is very much like what you may have used -- ``pycurl``, with extra impersonation support.


.. code-block:: python

    from curl_cffi import Curl, CurlOpt
    from io import BytesIO

    buffer = BytesIO()
    c = Curl()
    c.setopt(CurlOpt.URL, b'https://tls.browserleaks.com/json')
    c.setopt(CurlOpt.WRITEDATA, buffer)

    c.impersonate("chrome124")

    c.perform()
    c.close()
    body = buffer.getvalue()
    print(body.decode())

For a complete list of options, see :doc:`api`


Using ``CURLOPT_*`` in requests API
===================================

Sometimes, you know an option from libcurl, but we haven't exposed it in the requests API.
You can simply add the ``curl_options`` dict to apply the option.

.. code-block:: python

    from curl_cffi import CurlHttpVersion, CurlOpt, requests

    response = requests.get(
        "https://example.com",
        curl_options={CurlOpt.HTTP_VERSION: CurlHttpVersion.V1_1},
    )


.. note::

   Using curl_options is preferred over using ``session.curl.setopt``, the latter may get
   overriden internally, while the former is executed after all options have been set.


Selecting http version
======================

The recommended and default http version is http/2, the present and most widely used http version
as of 2025.

According to `Wikipedia <https://en.wikipedia.org/wiki/HTTP>`_, the marketshare is:

- HTTP/1.1, 33.8%
- HTTP/2, 35.3%
- HTTP/3, 30.9%

To change http versions, use the ``http_version`` parameter.

.. code-block:: python

   import curl_cffi
   curl_cffi.get("https://cloudflare-quic.com", http_version="v3")

Common values are: ``v1``, ``v2``, ``v3`` and ``v3only``.

To get the actual used http version, you need to compare the response field with const from libcurl:

.. code-block:: python

    >>> from curl_cffi import CurlHttpVersion
    >>> r = curl_cffi.get("https://example.com", http_version="v2")
    >>> r.http_version == CurlHttpVersion.V2_0
    True


Keeping session alive in http/2
======

With http/2, you can optionally send a ping frame to keep the connection alive when not actively using it.


.. code-block:: python

   from curl_cffi import Session

   s = Session()
   s.get("https://example.com")
   s.upkeep()

``AsyncSession`` also exposes ``upkeep`` for idle connections in its pool:

.. code-block:: python

   from curl_cffi import AsyncSession

   async with AsyncSession() as s:
       await s.get("https://example.com")
       await s.upkeep()


Connection reuse across threads
===============================

A synchronous ``Session`` keeps one curl handle per thread (``use_thread_local_curl``,
on by default), because a curl handle is not safe to use from several threads at once.
The connection pool lives inside each handle, so connections — and options that act on
the pool such as ``MAXCONNECTS`` — are only reused *within* a thread. Reusing the same
``Session`` from a thread pool therefore opens at least one connection per thread.

libcurl does **not** support sharing the connection cache between concurrent threads,
so there is no safe way to pool the actual connections across the thread-local handles.
If you need real connection reuse across workers, use one ``Session`` per worker, or the
``AsyncSession``, whose connections are shared within its event loop.

What you *can* share across threads is the DNS cache and the TLS session cache, which
cuts the cost of reconnecting to the same host (DNS lookups and TLS handshakes). Pass a
``CurlShare`` to the session:

.. code-block:: python

   from curl_cffi import CurlShare, Session

   share = CurlShare()  # shares DNS + TLS sessions, safe across threads
   with Session(curl_share=share) as s:
       s.get("https://example.com")
   share.close()

The share is attached to every handle the session creates, including the ones used for
streaming and WebSocket responses. ``AsyncSession`` accepts the same ``curl_share=``
argument, sharing the DNS and TLS caches across the handles in its pool.

Keep the share alive until all attached handles have closed. ``share.close()``
raises ``CurlError`` if any handle is still using it; close those handles before
retrying cleanup.

``CurlShare`` can also share the connection cache (``CurlShare(connect=True)``), but that
is only safe when the handles are used serially, never from multiple concurrent threads.
