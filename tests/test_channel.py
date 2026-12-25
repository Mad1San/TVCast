import unittest
from unittest.mock import Mock, patch

import app


class ChannelTests(unittest.TestCase):
    def setUp(self):
        saved = app.state.copy()
        self.addCleanup(app.state.update, saved)
        app.state.update(connected=False, url=None, active_url=None, queue=[], busy=False, gen=0)
        self.network = patch.object(app, "refresh_network")
        self.network.start()
        self.addCleanup(self.network.stop)
        self.addresses = patch.multiple(app, TV_CONTROL_URL="http://tv.test/control", PUBLIC_BASE_URL="http://server.test:7730")
        self.addresses.start()
        self.addCleanup(self.addresses.stop)

    def test_connect_starts_welcome_and_is_idempotent(self):
        with patch.object(app, "soap", return_value="") as soap:
            app.connect()
            count = soap.call_count
            app.connect()
        self.assertEqual(soap.call_count, count)
        self.assertTrue(app.state["connected"])
        self.assertIsNone(app.state["url"])
        self.assertTrue(any(call.args[0] == "SetAVTransportURI" for call in soap.call_args_list))

    def test_switching_source_keeps_the_tv_connection(self):
        app.state["connected"] = True
        with patch.object(app, "soap") as soap:
            app.cast("https://www.twitch.tv/cs2_maincast")
        soap.assert_not_called()
        self.assertEqual(app.state["url"], "https://www.twitch.tv/cs2_maincast")

    def test_finished_video_returns_to_welcome(self):
        app.state.update(connected=True, url="https://example.com/video.mp4", gen=3)
        app.source_finished(3, app.state["url"], False)
        self.assertTrue(app.state["connected"])
        self.assertIsNone(app.state["url"])

    def test_failed_source_returns_to_welcome_without_disconnecting(self):
        app.state.update(connected=True, url="broken", gen=3)
        app.source_finished(3, "broken", True)
        self.assertTrue(app.state["connected"])
        self.assertIsNone(app.state["url"])
        self.assertIsNotNone(app.state["error"])

    def test_finished_playlist_video_advances_without_tv_restart(self):
        app.state.update(connected=True, url="first", queue=app.queue_entries({"url": "second", "title": "Друге"}), gen=3)
        app.source_finished(3, "first", False)
        self.assertEqual(app.state["url"], "second")
        self.assertEqual(app.state["source"]["title"], "Друге")

    def test_stale_completion_does_not_replace_new_source(self):
        app.state.update(connected=True, url="new", gen=4)
        app.source_finished(3, "old", False)
        self.assertEqual(app.state["url"], "new")

    def test_stop_returns_to_welcome_without_sending_stop_to_tv(self):
        app.state.update(connected=True, url="video", paused=True)
        with patch.object(app, "soap") as soap:
            app.stop_media()
        soap.assert_not_called()
        self.assertTrue(app.state["connected"])
        self.assertIsNone(app.state["url"])
        self.assertFalse(app.state["paused"])

    def test_disconnect_stops_the_tv(self):
        app.state.update(connected=True, url="video", paused=True)
        with patch.object(app, "soap") as soap:
            app.disconnect()
        self.assertFalse(app.state["connected"])
        self.assertFalse(app.state["paused"])
        soap.assert_called_once_with("Stop", "<InstanceID>0</InstanceID>")

    def test_cast_requires_connection(self):
        with self.assertRaisesRegex(RuntimeError, "підключ"):
            app.cast("https://www.twitch.tv/cs2_maincast")

    def test_queue_starts_on_welcome_then_waits_and_can_be_skipped_or_edited(self):
        with self.assertRaises(RuntimeError):
            app.enqueue({"url": "https://example.com/a.mp4", "title": ""})
        app.state["connected"] = True
        headers = {"Referer": "https://example.com/"}
        with patch.object(app, "soap") as soap:
            for name in "abcd":
                app.enqueue({"url": f"https://example.com/{name}.mp4", "title": name, "kind": "media", "headers": headers})
            self.assertEqual(app.state["url"], "https://example.com/a.mp4")
            self.assertEqual([entry["title"] for entry in app.state["queue"]], ["b", "c", "d"])
            app.remove_from_queue(app.state["queue"][1]["id"])
            app.play_next()
            self.assertEqual(app.state["url"], "https://example.com/b.mp4")
            self.assertEqual(app.current_link()["headers"], headers)
            app.cast("https://example.com/now.mp4", {"url": "https://example.com/now.mp4", "title": "now"})
            self.assertEqual([entry["title"] for entry in app.state["queue"]], ["d"])
            app.clear_queue()
            with self.assertRaises(RuntimeError):
                app.play_next()
        soap.assert_not_called()
        self.assertEqual(app.state["url"], "https://example.com/now.mp4")

    def test_queued_playlist_is_expanded(self):
        app.state.update(connected=True, url="playing")
        entries = [{"url": f"https://www.youtube.com/watch?v={name}", "title": name} for name in "ab"]
        with patch.object(app, "expand_playlist", return_value=entries):
            app.enqueue({"url": "https://www.youtube.com/playlist?list=PL1", "title": ""})
        self.assertEqual([entry["title"] for entry in app.state["queue"]], ["a", "b"])
        self.assertEqual(app.state["url"], "playing")

    def test_failed_source_with_queue_does_not_announce_welcome(self):
        app.state.update(connected=True, url="broken", gen=3, queue=app.queue_entries({"url": "next", "title": ""}))
        app.source_finished(3, "broken", "403")
        self.assertEqual(app.state["url"], "next")
        self.assertNotIn("вітальний", app.state["error"])


if __name__ == "__main__":
    unittest.main()
