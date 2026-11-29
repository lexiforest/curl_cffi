"""Compare HTTP/1.1 streaming downloads against the unittest mock server.

Run with the project's test dependencies and compiled CFFI extension installed:
    python benchmark/stream.py --baseline-ref b1e4579 --reference-ref 1136731
"""

import argparse
import asyncio
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from statistics import median
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
MIB = 1024**2


def worker(args):
    source, mode, buffer_chunks = args.worker
    sys.path.insert(0, source)
    from curl_cffi import AsyncSession, Curl, CurlHttpVersion, Session

    options = {"http_version": CurlHttpVersion.V1_1, "accept_encoding": "identity"}
    if buffer_chunks != "original":
        options["stream_buffer_chunks"] = int(buffer_chunks)
    expected_size = args.size_mib * MIB
    url = f"{args.url}/download?size={expected_size}"
    expected_hash = sha256()
    block = bytes(range(256)) * 256
    for _ in range(expected_size // len(block)):
        expected_hash.update(block)

    def record(size, digest, wall_start, cpu_start):
        result = {
            "seconds": time.perf_counter() - wall_start,
            "cpu_seconds": time.process_time() - cpu_start,
        }
        if size != expected_size:
            raise RuntimeError(f"Incomplete download: {size} != {expected_size}")
        if digest is not None and digest.digest() != expected_hash.digest():
            raise RuntimeError("Downloaded body differs from mock-server payload")
        return result

    def download_sync(session, verify=False):
        digest = sha256() if verify else None
        size = 0
        wall_start, cpu_start = time.perf_counter(), time.process_time()
        with session.stream("GET", url, **options) as response:
            response.raise_for_status()
            for chunk in response.iter_content():
                size += len(chunk)
                if digest is not None:
                    digest.update(chunk)
        return record(size, digest, wall_start, cpu_start)

    async def download_async(session, verify=False):
        digest = sha256() if verify else None
        size = 0
        wall_start, cpu_start = time.perf_counter(), time.process_time()
        async with session.stream("GET", url, **options) as response:
            response.raise_for_status()
            async for chunk in response.aiter_content():
                size += len(chunk)
                if digest is not None:
                    digest.update(chunk)
        return record(size, digest, wall_start, cpu_start)

    async def run_async():
        async with AsyncSession(max_clients=1, timeout=30) as session:
            await download_async(session, verify=True)  # untimed warmup and integrity
            return [await download_async(session) for _ in range(args.repeats)]

    if mode == "sync":
        with Session(timeout=30) as session:
            download_sync(session, verify=True)
            samples = [download_sync(session) for _ in range(args.repeats)]
    else:
        samples = asyncio.run(run_async())

    with closing(Curl()) as curl:
        native_version = curl.version().decode()
    print(
        json.dumps(
            {
                "mode": mode,
                "buffer_chunks": buffer_chunks,
                "median_mib_s": args.size_mib / median(s["seconds"] for s in samples),
                "median_cpu_seconds": median(s["cpu_seconds"] for s in samples),
                "samples": samples,
                "native_version": native_version,
            }
        )
    )


def snapshot(ref, destination):
    """Export Python sources while holding the compiled native library constant."""
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=ROOT, text=True
    ).strip()
    archive = subprocess.check_output(
        ["git", "archive", "--format=zip", commit, "curl_cffi"], cwd=ROOT
    )
    with ZipFile(BytesIO(archive)) as files:
        files.extractall(destination)
    from curl_cffi import _wrapper

    # Main replaced the direct binding with a shim. Backport that call in old
    # snapshots so both versions can use the same compiled extension.
    aio_path = destination / "curl_cffi" / "aio.py"
    aio_source = aio_path.read_text()
    backported = (
        not hasattr(_wrapper.lib, "curl_multi_setopt")
        and hasattr(_wrapper.lib, "_curl_multi_setopt")
        and "lib.curl_multi_setopt(" in aio_source
    )
    if backported:
        aio_path.write_text(
            aio_source.replace("lib.curl_multi_setopt(", "lib._curl_multi_setopt(")
        )
    extension = Path(_wrapper.__file__)
    shutil.copy2(extension, destination / "curl_cffi" / extension.name)
    for pattern in ("*.dll", "*.dylib", "lib*.so*"):
        for library in extension.parent.glob(pattern):
            shutil.copy2(library, destination / "curl_cffi" / library.name)
    return commit, backported


@contextmanager
def mock_server(env):
    # Run separately so server work does not compete for the client's GIL.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryFile(mode="w+") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "tests.unittest.conftest:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--lifespan",
                "off",
                "--loop",
                "asyncio",
                "--http",
                "h11",
                "--no-access-log",
                "--log-level",
                "warning",
            ],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 15
            while True:
                if process.poll() is not None or time.monotonic() >= deadline:
                    log.seek(0)
                    raise RuntimeError(f"Mock server did not start:\n{log.read()}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            yield f"http://127.0.0.1:{port}"
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline-ref", help="Commit with the old queue implementation"
    )
    parser.add_argument(
        "--reference-ref", help="Optional unmodified one-chunk PR commit"
    )
    parser.add_argument("--buffers", type=int, nargs="+", default=[1, 4, 16, 64, 128])
    parser.add_argument("--size-mib", type=int, default=64)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", nargs=3, help=argparse.SUPPRESS)
    parser.add_argument("--url", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.size_mib < 1 or args.repeats < 1 or any(n < 1 for n in args.buffers):
        parser.error("sizes, buffer counts, and repeat counts must be positive")
    if args.worker:
        worker(args)
        return
    if not args.baseline_ref:
        parser.error("--baseline-ref is required")

    sys.path.insert(0, str(ROOT))
    env = {
        key: value
        for key, value in os.environ.items()
        if key.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
    }
    env["NO_PROXY"] = "127.0.0.1,localhost"
    results = []
    with tempfile.TemporaryDirectory(prefix="curl-stream-bench-") as temp:
        cases = []
        for label, ref in [
            ("old", args.baseline_ref),
            ("one-chunk", args.reference_ref),
        ]:
            if ref:
                directory = Path(temp) / label
                commit, backported = snapshot(ref, directory)
                cases.append((label, directory, "original", commit, backported))
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        cases.extend((f"buffer-{n}", ROOT, str(n), head, False) for n in args.buffers)
        with mock_server(env) as url:
            for mode in ("sync", "async"):
                for label, source, chunks, commit, backported in cases:
                    completed = subprocess.run(
                        [
                            sys.executable,
                            str(Path(__file__).resolve()),
                            "--worker",
                            str(source),
                            mode,
                            chunks,
                            "--url",
                            url,
                            "--size-mib",
                            str(args.size_mib),
                            "--repeats",
                            str(args.repeats),
                        ],
                        cwd=source,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30 * (args.repeats + 2),
                        check=False,
                    )
                    if completed.returncode:
                        raise RuntimeError(
                            f"{label}/{mode} failed:\n{completed.stderr}"
                        )
                    result = json.loads(completed.stdout)
                    result.update(
                        label=label,
                        commit=commit,
                        working_tree=source == ROOT,
                        multi_setopt_shim_backported=backported,
                    )
                    results.append(result)
                    print(
                        f"{mode:5} {label:12} {result['median_mib_s']:8.1f} MiB/s"
                        f"  CPU {result['median_cpu_seconds']:.3f}s",
                        flush=True,
                    )
    report = {
        "python": sys.version,
        "platform": platform.platform(),
        "size_mib": args.size_mib,
        "repeats": args.repeats,
        "protocol": "HTTP/1.1 loopback, identity encoding",
        "results": results,
    }
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
