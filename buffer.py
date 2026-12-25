from concurrent.futures import Future, ThreadPoolExecutor
import math
import ssl
import threading
import time
import urllib.request

CHUNK = 2 << 20
WORKERS = 4
CONTEXT = ssl.create_default_context()
if not CONTEXT.cert_store_stats()["x509_ca"]:
    CONTEXT.load_verify_locations("/etc/ssl/cert.pem")


class Prefetch:
    """Read-ahead cache over HTTP range requests.

    Parallel chunk requests get past per-connection throttling, and fetching ahead of the realtime reader
    absorbs throughput dips. Raises on servers without range support so callers can read them directly.
    """
    def __init__(self, url, headers, duration=None, seconds=20):
        self.url = url
        self.headers = headers
        data, self.size = self.fetch_range(0, CHUNK - 1)
        self.last = (self.size - 1) // CHUNK
        self.ahead = max(4, min(64, math.ceil(self.size / duration * seconds / CHUNK))) if duration else 8
        first = Future()
        first.set_result(data)
        self.chunks = {0: first}
        self.readers = {}
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(WORKERS)

    def fetch_range(self, start, end):
        request = urllib.request.Request(self.url, headers={**self.headers, "Range": f"bytes={start}-{end}"})
        with urllib.request.urlopen(request, timeout=15, context=CONTEXT) as response:
            total = (response.headers.get("Content-Range") or "").rpartition("/")[2]
            if response.status != 206 or not total.isdigit():
                raise RuntimeError("Сервер не підтримує завантаження частинами")
            return response.read(), int(total)

    def fetch(self, index):
        start = index * CHUNK
        end = min(self.size, start + CHUNK) - 1
        for attempt in range(5):
            try:
                data, _ = self.fetch_range(start, end)
                if len(data) == end - start + 1:
                    return data
            except Exception:
                if attempt == 4:
                    raise
            time.sleep(1)
        raise RuntimeError("Неповна частина відео")

    def window(self, reader, index):
        with self.lock:
            self.readers[reader] = index
            for position in range(index, min(index + self.ahead, self.last + 1)):
                if position not in self.chunks:
                    self.chunks[position] = self.executor.submit(self.fetch, position)
            self.trim()
            return self.chunks[index]

    def trim(self):
        keep = {position for index in self.readers.values() for position in range(index - 1, index + self.ahead)}
        for position in [position for position in self.chunks if position not in keep]:
            self.chunks.pop(position).cancel()

    def stream(self, start, end):
        reader = object()
        try:
            position = start
            while position <= end:
                index = position // CHUNK
                future = self.window(reader, index)
                try:
                    data = future.result(timeout=60)
                except Exception:
                    with self.lock:
                        if self.chunks.get(index) is future:
                            del self.chunks[index]
                    raise
                piece = data[position - index * CHUNK:end - index * CHUNK + 1]
                yield piece
                position += len(piece)
        finally:
            with self.lock:
                self.readers.pop(reader, None)
                self.trim()

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)
        with self.lock:
            self.readers.clear()
            self.chunks.clear()
