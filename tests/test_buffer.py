from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import threading
import unittest
from unittest.mock import patch

from tvcast import buffer
from tvcast.buffer import Prefetch

DATA = os.urandom(buffer.CHUNK * 5 + 1234)


class RangeHandler(BaseHTTPRequestHandler):
    ranges = True
    requests = []

    def do_GET(self):
        requested = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
        type(self).requests.append(self.headers.get("Range"))
        if not self.ranges or not requested:
            self.send_response(200)
            self.send_header("Content-Length", str(len(DATA)))
            self.end_headers()
            return self.wfile.write(DATA)
        start, end = int(requested[1]), min(int(requested[2]), len(DATA) - 1)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self.wfile.write(DATA[start:end + 1])

    def log_message(self, *args):
        pass


class PrefetchTests(unittest.TestCase):
    def setUp(self):
        RangeHandler.ranges = True
        RangeHandler.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/video"

    def test_streams_any_range_in_parallel_chunks(self):
        prefetch = Prefetch(self.url, {})
        self.addCleanup(prefetch.close)
        self.assertEqual(prefetch.size, len(DATA))
        self.assertEqual(b"".join(prefetch.stream(0, len(DATA) - 1)), DATA)
        start = buffer.CHUNK * 3 + 77
        self.assertEqual(b"".join(prefetch.stream(start, start + 10)), DATA[start:start + 11])
        self.assertTrue(all(value.startswith("bytes=") for value in RangeHandler.requests))

    def test_cache_holds_only_reader_window(self):
        with patch.object(buffer, "CHUNK", 1024):
            prefetch = Prefetch(self.url, {}, duration=len(DATA) / 1024, seconds=4)
            self.addCleanup(prefetch.close)
            reader = prefetch.stream(0, len(DATA) - 1)
            for _ in range(20):
                next(reader)
            self.assertLessEqual(len(prefetch.chunks), prefetch.ahead + 1)
            self.assertTrue(all(19 - 1 <= index < 19 + prefetch.ahead for index in prefetch.chunks))
            reader.close()
            self.assertEqual(prefetch.chunks, {})

    def test_server_without_ranges_is_rejected(self):
        RangeHandler.ranges = False
        with self.assertRaises(RuntimeError):
            Prefetch(self.url, {})


if __name__ == "__main__":
    unittest.main()
