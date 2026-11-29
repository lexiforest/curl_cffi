Benchmark
======

benchmark between curl_cffi and other python http clients

Sync clients
------

- curl_cffi
- requests
- pycurl
- [python-tls-client](https://github.com/FlorianREGAZ/Python-Tls-Client.git)
- httpx

Async clients
------

- curl_cffi
- httpx
- aiohttp

Target
------

All the clients run with session/client enabled.

HTTP response streaming
------

`stream.py` compares the old unbounded queue implementation, the original
one-chunk streaming PR, and the working tree with configurable chunk limits:

```sh
uv run --no-sync python benchmark/stream.py \
    --baseline-ref b1e4579 --reference-ref 1136731 \
    --size-mib 64 --repeats 5 --buffers 1 4 16 64 128 \
    --output /tmp/stream-benchmark.json
```

Install the project's test dependencies and build its CFFI extension first.
The selected commits must exist locally. Historical Python sources are exported
to temporary directories and use the same compiled extension and libcurl as the
working tree; this isolates Python implementation changes and requires compatible
native bindings. If the extension only exposes the new multi-option shim, the
benchmark backports that call to historical snapshots and records
`multi_setopt_shim_backported` in the JSON results. No checkout changes are made.

The unittest mock server runs in a separate process and serves a deterministic
body from memory over loopback HTTP/1.1 without compression. Each client case runs
in a fresh process, verifies the body's SHA-256 during an excluded warmup, then
times full downloads including request setup and stream cleanup. Timed iterations
check byte counts but do not hash or accumulate the body. The report includes
median MiB/s, client CPU time, individual samples, source commits, and native
library version. Working-tree results include uncommitted changes.

These are single-stream, fast-consumer measurements, not HTTP/2 or HTTP/3
multiplexing, slow-consumer memory, or WAN benchmarks. Repeat on the target
platform before drawing broader performance conclusions.

Measured on macOS arm64, Python 3.10.20, with local libcurl 8.23.0-IMPERSONATE
(2026-11-29). Each result is the median of seven 256 MiB downloads after warmup:

| Implementation / buffer limit | Sync MiB/s | Async MiB/s |
| --- | ---: | ---: |
| Old queues (`b1e4579`) | 1,270 | 3,135 |
| Original one-chunk PR (`1136731`) | 2,298 | 484 |
| Configurable buffer: 1 chunk | 2,246 | 485 |
| 16 chunks | 4,168 | 2,110 |
| 32 chunks | 4,180 | 3,185 |
| 64 chunks (default) | 4,030 | 3,615 |
| 128 chunks | 4,110 | 3,627 |

64 chunks reaches approximately the same async throughput as 128 with half the
pending-chunk capacity. Sync performance changes little beyond 16 chunks. This
motivates the default of 64; callers can select 1 for minimal Python read-ahead.
These limits do not bound libcurl's internal buffers or operating-system buffers.

WebSocket
------

Two distinct benchmarks are provided to evaluate the performance of the WebSocket implementation under different conditions.

1. Simple Throughput Test ([client](ws_bench_1_client.py), [sync client](ws_bench_1_client_sync.py), [server](ws_bench_1_server.py))

    This is a lightweight, in-memory benchmark designed to measure the raw throughput and overhead of the WebSocket client. The server sends a repeating chunk of random bytes from memory, and the client receives it. This test is useful for quick sanity checks and detecting performance regressions under ideal, CPU-cached conditions.

2. Verified Streaming Test ([async](ws_bench_2.py), [sync](ws_bench_2_sync.py))

    This is a rigorous, end-to-end test. It first generates a multi-gigabyte file of random data and its SHA256 hash. The benchmark then streams this file from disk over the WebSocket connection. The receiving end calculates the hash of the incoming stream and verifies it against the original, ensuring complete data integrity.

    It measures the performance of the entire system pipeline, including Disk I/O speed, CPU hashing speed, and network transfer. On many systems, it is likely to be bottlenecked by the CPU's hashing performance or the disk speed. The result of the first run should be discarded as this reflects disk read speed rather than code performance, when the file is not cached in RAM.

Prerequisites
------

- Python 3.10+
- Pip packages

```bash
pip install aiohttp curl_cffi
```

> `uvloop` is highly recommended for performance on Linux and macOS. The benchmarks will automatically fall back to the standard asyncio event loop if it is not installed or on Windows.

Setup
------

1. TLS certificate (optional)

    These benchmarks are configured to use WSS (secure WebSockets) by default on Linux and macOS. To generate a self-signed certificate:

    ```bash
    openssl req -x509 -newkey rsa:2048 -nodes -keyout localhost.key -out localhost.crt -days 365 -subj "/CN=localhost"
    ```

    > **Note**: If you are on any platform and skip certificate generation, the benchmarks will use the insecure `ws://` instead.

2. Configuration

    The benchmark parameters (total data size, chunk size) can be modified by editing the [`TestConfig`](ws_bench_utils.py#L80) class. By default, both benchmarks are configured for `10 GiB` of data transfer.

WebSocket Benchmarks
------

It is recommended to run the server and client in separate terminal windows.

Benchmark 1: Simple Throughput Test
------

1. Start the Server:

    ```bash
    python ws_bench_1_server.py
    ```

2. Run the Client:

    ```bash
    # Async
    python ws_bench_1_client.py

    # Sync
    python ws_bench_1_client_sync.py
    ```

> The client can print a constant stream of dots to stderr to debug starvation. Printing to the console isn't a constant cost and invalidates the performance results. To enable it, set the boolean in [`TestConfig`](ws_bench_utils.py#L105) to `True` and re-run.

Benchmark 2: Verified Streaming Test
------

1. Generate Test File (Initial Setup):

    This command will create a large (`10 GiB`) file named `testdata.bin` and its hash:

    ```bash
    python ws_bench_2.py generate
    ```

    > Ensure you have sufficient disk space available

2. Start the Server:

    ```bash
    python ws_bench_2.py server

    # Sync
    python ws_bench_2_sync.py server
    ```

3. Run the Client (Choose one):

    > This benchmark requires enough available RAM **equal to the size of the random data** (e.g. `10 GiB`).

    - To test download speed (server sends, client receives):

    ```bash
    python ws_bench_2.py client --test download

    # Sync
    python ws_bench_2_sync.py client --test download
    ```

    - To test upload speed (client sends, server receives):

    ```bash
    python ws_bench_2.py client --test upload

    # Sync
    python ws_bench_2_sync.py client --test upload
    ```

Performance Considerations
------

Benchmark results can vary significantly based on system-level factors. The following should be kept in mind:

- **Loopback Interface**: These tests run on the loopback interface (`127.0.0.1`), which does not represent real-world internet conditions (latency, packet loss, etc.).

- **CPU Affinity**: For maximum consistency, especially on multi-core or multi-CPU (NUMA) systems, you can pin the server and client processes to specific CPU cores. This avoids performance penalties from processes migrating between cores or crossing CPU socket boundaries.

    **On Linux:**
    Use `taskset` to specify a CPU core (e.g., core 0 for the server, core 1 for the client).

    ```bash
    # Terminal 1
    taskset -c 0 python ws_bench_1_server.py

    # Terminal 2
    taskset -c 1 python ws_bench_1_client.py
    ```

    **On Windows:**
    Use the `start /affinity` command. The affinity mask is a hexadecimal number (`1` for CPU 0, `2` for CPU 1, `4` for CPU 2, etc.).

    ```powershell
    # PowerShell/CMD 1
    start /affinity 1 python ws_bench_1_server.py

    # PowerShell/CMD 2
    start /affinity 2 python ws_bench_1_client.py
    ```

- **Concurrent Tests**: The [`ws_bench_1_client.py`](ws_bench_1_client.py) / [`ws_bench_1_client_sync.py`](ws_bench_1_client_sync.py) benchmark mode can be changed to download/upload/concurrent by changing the [`BenchmarkDirection`](ws_bench_utils.py#L104) enum. A concurrent test completes when both directions finish.

- **Queue Sizes**: Adjust the [`send_queue`](ws_bench_utils.py#L94) and [`recv_queue`](ws_bench_utils.py#L93) sizes within the [`TestConfig`](ws_bench_utils.py#L80) dataclass to observe the impact on performance and backpressure for the async implementation.
