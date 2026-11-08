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
        app.state.update(connected=True, url="first", queue=["second"], gen=3)
        app.source_finished(3, "first", False)
        self.assertEqual(app.state["url"], "second")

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


if __name__ == "__main__":
    unittest.main()
