Compatibility with requests
***************************

Although we try our best to mimic the requests API, some functionality is not easy to implement and left out.
Here are a list of known incompatibilities:

- files API are slightly different, but more error-proof.
- empty-domains cookies may lost during redirects, tracked in `#55 <https://github.com/lexiforest/curl_cffi/issues/55>`_.
- streaming response objects cannot be pickled; non-streaming responses can.
- The ``requests`` proxies dict is supported, but we prefer ``proxy=...``, unless you really use different proxies for http and https.
- You can use use transports/adapters, instead, you can use ``curl_cffi`` as adapter for ``reuqests``.


Transports and Adapters
=======================

``curl_cffi`` is deeply coupled with ``libcurl-impersonate``. Unlike ``requests`` or ``httpx``,
There is no way to use a different networking library or mount different adapters.

Alternatively, you can use ``curl-cffi`` as a requests adapter via `curl-adapter <https://github.com/el1s7/curl-adapter>`_.
In this way, you get the full functionality of requests.


Raw response bodies
===================

In Requests, ``stream=True`` lets you choose how to read the body after the
response arrives. Read ``r.raw.read()`` for the encoded bytes, or use
``r.content`` or ``r.iter_content()`` to decode supported encodings. These
accessors share the same stream, so reading one consumes bytes for the others.

In ``curl_cffi``, things are slightly different. ``libcurl`` usually boundles
the ability to decompress automatically. So by default, up to version 0.18,
``curl_cffi`` decompress for you and there are no options.

Since v0.18, we introduced a new option: ``auto_decompress``, which is by default
true, keeping backwards compatibility.

To keep the encoded bytes, set ``auto_decompress=False`` on the request or
session. This works with both buffered and streaming responses.

.. code-block:: python

    import curl_cffi

    r = curl_cffi.get("https://httpbin.org/gzip", auto_decompress=False)
    encoded = r.raw.read()
    encoding = r.headers.get("Content-Encoding", "identity")
    decoded = curl_cffi.decompress(encoded, encoding)

In this mode, ``r.content`` stays ``b""`` and ``r.text`` stays ``""``, even if the
server sends an uncompressed body. Calling ``r.json()`` raises ``JSONDecodeError``.
To read chunks, use ``r.iter_raw()`` or ``r.aiter_raw()``. The decoded iterators
``r.iter_content()`` and ``r.aiter_content()`` raise ``ValueError``.
