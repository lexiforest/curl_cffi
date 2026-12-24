"""Incremental HTTP content decoding with libcurl-impersonate."""

from collections.abc import Iterable, Iterator
from threading import RLock

from .._wrapper import ffi, lib
from .exceptions import ContentDecodingError

_ENCODINGS = {
    "gzip": lib.CURL_DECOMPRESS_GZIP,
    "x-gzip": lib.CURL_DECOMPRESS_GZIP,
    "deflate": lib.CURL_DECOMPRESS_DEFLATE,
    "raw-deflate": lib.CURL_DECOMPRESS_RAW_DEFLATE,
    "br": lib.CURL_DECOMPRESS_BROTLI,
    "zstd": lib.CURL_DECOMPRESS_ZSTD,
}
_BUFFER_SIZE = 64 * 1024


class _Decoder:
    def __init__(self, name: str):
        if name not in _ENCODINGS:
            raise ContentDecodingError(f"Unsupported content encoding {name!r}")
        self.name = name
        self.handle = self._create()
        self.done = False
        self.buffer = ffi.new("char[]", _BUFFER_SIZE)
        self.output = ffi.new(
            "CURL_DECOMPRESS_OUT_BUFFER *", [self.buffer, _BUFFER_SIZE, 0]
        )
        self._prefix = b"" if name == "deflate" else None

    def _create(self):
        handle = lib.curl_decompress_create(_ENCODINGS[self.name])
        if handle == ffi.NULL:
            raise ContentDecodingError(f"Could not initialize {self.name} decoder")
        return ffi.gc(handle, lib.curl_decompress_free)

    def decode(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        for chunk in chunks:
            if not chunk:
                continue
            # Some HTTP servers send raw DEFLATE. Inspect the two-byte zlib
            # header before emitting anything, even when split across reads.
            if self._prefix is not None:
                chunk = self._prefix + chunk
                if len(chunk) < 2:
                    self._prefix = chunk
                    continue
                self._prefix = None
                if (chunk[0] & 15) != 8 or int.from_bytes(chunk[:2], "big") % 31:
                    self.name = "raw-deflate"
                    self.handle = self._create()
            # Keep the borrowed buffer alive until all input has been consumed.
            src = ffi.from_buffer("const unsigned char[]", chunk)
            source = ffi.new("CURL_DECOMPRESS_IN_BUFFER *", [src, len(src), 0])
            while True:
                if self.done:
                    if self.name not in ("gzip", "x-gzip", "zstd"):
                        raise ContentDecodingError(f"Trailing data after {self.name}")
                    self.handle = self._create()
                    self.done = False

                self.output.pos = 0
                status = lib.curl_decompress_stream(self.handle, self.output, source)
                if status == lib.CURL_DECOMPRESS_ERROR:
                    message = ffi.string(lib.curl_decompress_error(self.handle))
                    raise ContentDecodingError(message.decode(errors="replace"))
                if self.output.pos:
                    yield ffi.buffer(self.buffer, self.output.pos)[:]
                if status == lib.CURL_DECOMPRESS_NEEDS_MORE_INPUT:
                    break
                if status == lib.CURL_DECOMPRESS_DONE:
                    self.done = True
                    if source.pos == source.size:
                        break
                # Drain NEEDS_MORE_OUTPUT even if all input was consumed.


class Decompressor:
    """Decode an HTTP Content-Encoding incrementally, in reverse encoding order.

    Call ``decompress`` for each chunk, then ``finish`` at EOF to detect truncation.
    Closing early discards the decoder without checking for EOF.
    """

    def __init__(self, encoding: str):
        names = [name.strip().lower() for name in encoding.split(",")]
        # Match libcurl's MAX_ENCODE_STACK before allocating native decoders.
        if len(names) > 5:
            raise ContentDecodingError("Too many content encodings")
        self._decoders = [
            _Decoder(name) for name in reversed(names) if name and name != "identity"
        ]
        self._closed = False
        self._lock = RLock()

    def decompress(self, data: bytes) -> bytes:
        """Return all bytes decoded from this chunk, possibly empty."""
        with self._lock:
            if self._closed:
                raise ValueError("Decompressor is closed")
            chunks: Iterable[bytes] = (data,)
            for decoder in self._decoders:
                chunks = decoder.decode(chunks)
            return b"".join(chunks)

    def finish(self) -> None:
        """Close the decoder and raise ContentDecodingError for incomplete input."""
        with self._lock:
            try:
                for decoder in self._decoders:
                    if not decoder.done:
                        raise ContentDecodingError(f"Truncated {decoder.name} data")
            finally:
                self.close()

    def close(self) -> None:
        """Release resources without validating the end of the stream."""
        with self._lock:
            self._closed = True
            self._decoders.clear()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def decompress(data: bytes, encoding: str) -> bytes:
    """Decode a complete body with the supplied HTTP Content-Encoding value."""
    with Decompressor(encoding) as decoder:
        result = decoder.decompress(data)
        decoder.finish()
        return result
