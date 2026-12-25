from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app
from tvcast.links import Links


class LinkTests(unittest.TestCase):
    def test_links_are_named_renamed_deleted_and_survive_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "links.json"
            links = Links()
            links.open(path)
            links.save({"url": "https://www.twitch.tv/cs2_maincast", "name": " CS2 "})
            links.save({"url": "https://www.twitch.tv/cs2_maincast", "name": ""})
            restored = Links()
            restored.open(path)
            self.assertEqual([(link["name"], link["url"]) for link in restored.snapshot()],
                             [("www.twitch.tv/cs2_maincast", "https://www.twitch.tv/cs2_maincast")])
            restored.delete("https://www.twitch.tv/cs2_maincast")
            self.assertEqual(restored.snapshot(), [])
            for url in ("javascript:alert(1)", None, "file:///etc/passwd"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    restored.save({"url": url, "name": "x"})

    def test_saved_stream_keeps_what_playback_needs_and_is_refreshed_from_its_page(self):
        page = "https://sweet.tv/tv/1"
        links = Links()
        links.items = [{"name": "1+1", "url": page, "page": True}]
        for url in ("https://hls.example/old", "https://hls.example/new"):
            source = {"url": url, "kind": "media", "headers": {"User-Agent": "Chrome", "Referer": page}, "page_url": page}
            with patch.dict(app.state, url=url, source=source):
                links.save({**app.current_link(), "name": "1+1"})
        self.assertEqual(links.snapshot(), [{"name": "1+1", **source}])
        with patch.dict(app.state, url=None, source=None):
            self.assertIsNone(app.current_link())


if __name__ == "__main__":
    unittest.main()
