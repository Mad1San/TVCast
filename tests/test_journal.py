import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import app
from tvcast.journal import Journal, describe
from tvcast.playout import Source, Stability


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.journal = Journal()
        patcher = patch.object(app, "journal", self.journal)
        patcher.start()
        self.addCleanup(patcher.stop)
        saved = app.state.copy()
        self.addCleanup(app.state.update, saved)

    def test_entries_survive_restart_hide_tokens_and_can_be_cleared(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            self.journal.open(path)
            self.journal.add("info", "перша", url="https://cdn.example/a.m3u8?token=secret")
            self.journal.add("error", "друга", detail="403 for 'https://cdn.example/b.m3u8?token=secret'")
            self.assertNotIn("secret", path.read_text(encoding="utf-8"))
            restored = Journal()
            restored.open(path)
            self.assertEqual([entry["event"] for entry in restored.snapshot()], ["друга", "перша"])
            self.assertIn("https://cdn.example/b.m3u8?…'", restored.snapshot()[0]["detail"])
            restored.clear()
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [])

    def test_failed_source_is_logged_with_its_reason(self):
        app.state.update(connected=True, url="https://cdn.example/live.m3u8", source={"title": "1+1"}, gen=3, queue=[])
        app.source_finished(2, "https://cdn.example/live.m3u8", "застаріле")
        self.assertEqual(self.journal.snapshot(), [])
        app.source_finished(3, "https://cdn.example/live.m3u8", "HTTP error 403 Forbidden")
        entry = self.journal.snapshot()[0]
        self.assertEqual((entry["level"], entry["title"], entry["detail"]), ("error", "1+1", "HTTP error 403 Forbidden"))

    def test_history_entry_can_be_saved_as_a_playable_stream(self):
        source = {"url": "https://hls.example/live?token=1", "kind": "media", "headers": {"User-Agent": "Chrome"},
                  "page_url": "https://sweet.tv/tv/1", "title": "1+1"}
        app.state.update(connected=True, url=source["url"], source=source, active_url=None)
        app.publish_source(source["url"], Mock(preview=None, stats=None))
        entry = self.journal.snapshot()[0]
        self.assertEqual(entry["link"], {key: source[key] for key in ("url", "kind", "headers", "page_url")})
        self.assertNotIn("token", entry["url"])

    def test_reason_comes_from_ffmpeg_stderr(self):
        process = subprocess.Popen(["sh", "-c", "echo frame=1 >&2; echo 'Invalid data found' >&2; exit 3"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        source = Source(process, [process], Mock(), None, stats=Stability(process.stderr))
        self.assertEqual(source.failure(), "Invalid data found")
        source.close()
        self.assertEqual(describe(subprocess.CalledProcessError(1, "ffprobe", stderr=b"403 Forbidden\n")), "403 Forbidden")
        self.assertEqual(describe(TimeoutError()), "TimeoutError")

    def test_rejected_command_is_logged(self):
        handler = object.__new__(app.Handler)
        handler.command, handler.path = "POST", "/api/cast"
        handler.send_response = handler.send_header = handler.end_headers = Mock()
        handler.wfile = Mock()
        handler._json(502, {"error": "Спершу підключіться до телевізора"})
        self.assertEqual(self.journal.snapshot()[0]["detail"], "/api/cast: Спершу підключіться до телевізора")


if __name__ == "__main__":
    unittest.main()
