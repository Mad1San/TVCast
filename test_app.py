import io
import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app


class TwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.media = os.path.join(cls.tmp.name, "sample.ts")
        subprocess.run([
            "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=size=64x64:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440", "-t", "1",
            "-c:v", "libx264", "-c:a", "aac", "-f", "mpegts", cls.media,
        ], check=True, timeout=15)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.saved_state = app.state.copy()
        self.addCleanup(app.state.update, self.saved_state)
        self.handler = object.__new__(app.Handler)
        self.handler.headers = {}
        self.handler.send_response = Mock()
        self.handler.send_header = Mock()
        self.handler.end_headers = Mock()
        class Sample(io.BytesIO):
            def write(self, chunk):
                result = super().write(chunk)
                if self.tell() >= 16384:
                    raise BrokenPipeError
                return result

        self.handler.wfile = Sample()
        app.state.update(connected=True, active_url=None)

    def test_twitch_hosts(self):
        for host in ("twitch.tv", "www.twitch.tv", "m.twitch.tv", "WWW.TWITCH.TV"):
            with self.subTest(host=host):
                self.assertTrue(app.is_twitch(f"https://{host}/cs2_maincast?referrer=raid"))
        for url in ("https://twitch.tv.evil.example/channel", "https://example.com/twitch.tv/cs2_maincast",
                    "https://example.com/?url=https://www.twitch.tv/cs2_maincast"):
            with self.subTest(url=url):
                self.assertFalse(app.is_twitch(url))

    def assert_av_stream(self):
        result = subprocess.run([
            "ffprobe", "-v", "error", "-show_streams", "-of", "json", "-i", "pipe:0",
        ], input=self.handler.wfile.getvalue(), capture_output=True, check=True, timeout=15)
        codecs = {s["codec_type"]: s["codec_name"] for s in json.loads(result.stdout)["streams"]}
        self.assertEqual(codecs, {"video": "h264", "audio": "aac"})
        video = next(s for s in json.loads(result.stdout)["streams"] if s["codec_type"] == "video")
        self.assertEqual((video["width"], video["height"], video["sample_aspect_ratio"]), (1920, 1080, "1:1"))

    def test_twitch_stream_preserves_video_and_audio(self):
        app.state.update(url="https://www.twitch.tv/cs2_maincast")
        self.handler.client_address = ("192.168.1.210", 12345)
        track = subprocess.Popen(["cat", self.media], stdout=subprocess.PIPE)
        with patch.object(app, "ytdlp_track", return_value=track) as extract:
            self.handler._stream()
        extract.assert_called_once()
        self.assertIsNotNone(track.poll())
        self.assert_av_stream()

    def test_direct_stream_still_works(self):
        app.state.update(url=self.media)
        self.handler.client_address = ("192.168.1.210", 12345)
        with patch.object(app, "ytdlp_track") as extract:
            self.handler._stream()
        extract.assert_not_called()
        self.assert_av_stream()

    def post(self, path, body):
        data = json.dumps(body).encode()
        self.handler.path = path
        self.handler.rfile = io.BytesIO(data)
        self.handler.headers = {"Content-Length": str(len(data))}
        self.handler._json = Mock()
        self.handler.do_POST()
        return self.handler._json.call_args.args[0]

    def test_seek_restarts_media_at_position(self):
        url = "https://www.youtube.com/watch?v=x"
        app.state.update(connected=True, url=url, active_url=url, gen=3, start=0, since=1,
                         media={"url": url, "duration": 600})
        self.assertEqual(self.post("/api/seek", {"position": 120}), 200)
        self.assertEqual((app.state["start"], app.state["since"], app.state["gen"]), (120, None, 4))
        self.assertEqual(self.post("/api/seek", {"position": 9000}), 200)
        self.assertEqual(app.state["start"], 599)
        self.assertEqual(self.post("/api/seek", {"position": "x"}), 400)

    def test_live_source_cannot_seek(self):
        url = "https://www.twitch.tv/cs2_maincast"
        app.state.update(connected=True, url=url, active_url=url, gen=3, media={"url": url, "duration": None})
        self.assertEqual(self.post("/api/seek", {"position": 30}), 409)
        self.assertEqual(app.state["gen"], 3)

    def test_pause_freezes_position_and_resume_keeps_it(self):
        url = "https://example.com/video.mp4"
        app.state.update(connected=True, url=url, active_url=url, gen=3, start=10, since=100,
                         media={"url": url, "duration": 600})
        with patch.object(app.time, "monotonic", return_value=125):
            self.assertEqual(self.post("/api/pause", {"paused": True}), 200)
        self.assertEqual((app.state["start"], app.state["since"], app.state["gen"]), (35, None, 4))
        with patch.object(app, "tv_state", return_value="PLAYING"), \
                patch.object(app.time, "monotonic", return_value=180):
            status = app.status_snapshot()
        self.assertTrue(status["paused"])
        self.assertEqual(status["position"], 35)
        self.assertEqual(self.post("/api/pause", {"paused": True}), 200)
        self.assertEqual(app.state["gen"], 4)
        self.assertEqual(self.post("/api/pause", {"paused": False}), 200)
        self.assertFalse(app.state["paused"])
        self.assertEqual((app.state["start"], app.state["since"], app.state["gen"]), (35, None, 5))
        with patch.object(app.time, "monotonic", return_value=200):
            app.publish_source(url, SimpleNamespace(preview="preview.jpg", stats=None))
        self.assertEqual(app.state["since"], 200)

    def test_pause_rejects_unavailable_sources_and_invalid_values(self):
        url = "https://example.com/video.mp4"
        for changes in ({"connected": False}, {"active_url": None}, {"active_url": "old"},
                        {"media": {"url": url, "duration": None}}):
            app.state.update(connected=True, url=url, active_url=url, gen=3,
                             media={"url": url, "duration": 600})
            app.state.update(changes)
            self.assertEqual(self.post("/api/pause", {"paused": True}), 409)
            self.assertEqual(app.state["gen"], 3)
        for value in (None, "true", 1):
            self.assertEqual(self.post("/api/pause", {"paused": value}), 400)

    def test_seek_while_paused_keeps_pause_and_clock_stopped(self):
        url = "https://example.com/video.mp4"
        app.state.update(connected=True, url=url, active_url=url, gen=3, start=10, since=None,
                         paused=True, media={"url": url, "duration": 600})
        self.assertEqual(self.post("/api/seek", {"position": 120}), 200)
        app.publish_source(url, SimpleNamespace(preview="preview.jpg", stats=None))
        self.assertTrue(app.state["paused"])
        self.assertEqual(app.state["start"], 120)
        self.assertIsNone(app.state["since"])

    def test_quality_change_restarts_ytdlp_source_at_current_position(self):
        url = "https://www.youtube.com/watch?v=x"
        app.state.update(connected=True, url=url, active_url=url, source=None, gen=3, start=10, since=100,
                         paused=False, media={"url": url, "duration": 600, "resolved": {}, "height": None})
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(app, "QUALITY_FILE", app.Path(directory) / "quality.json"), \
                patch.dict(app.quality, {"height": None}), patch.object(app.time, "monotonic", return_value=130):
            self.assertEqual(self.post("/api/quality", {"height": 720}), 200)
            self.assertEqual((app.quality["height"], app.state["start"], app.state["since"], app.state["gen"]),
                             (720, 40, None, 4))
            self.assertEqual(json.loads((app.Path(directory) / "quality.json").read_text()), {"height": 720})
            self.assertEqual(self.post("/api/quality", {"height": 720}), 200)
            self.assertEqual(app.state["gen"], 4)
            self.assertEqual(self.post("/api/quality", {"height": 721}), 400)
            app.state.update(url="https://example.com/video.mp4", active_url="https://example.com/video.mp4")
            self.assertEqual(self.post("/api/quality", {"height": None}), 200)
            self.assertEqual(app.state["gen"], 4)

    def test_quality_limits_ytdlp_resolution(self):
        with patch.object(app.subprocess, "Popen") as popen:
            app.ytdlp_track("https://www.twitch.tv/x", "best", {}, 480)
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("-S") + 1], "res:480")
        with patch.object(app.subprocess, "Popen") as popen:
            app.ytdlp_track("https://www.twitch.tv/x", "best")
        self.assertNotIn("-S", popen.call_args.args[0])

    def test_status_reports_tv_that_stopped_pulling_the_stream(self):
        app.state.update(connected=True, busy=False, stream_lost=100)
        with patch.object(app, "tv_state", return_value="STOPPED"), patch.dict(app.clients, {}, clear=True):
            with patch.object(app.time, "monotonic", return_value=105):
                self.assertFalse(app.status_snapshot()["tv_dropped"])
            with patch.object(app.time, "monotonic", return_value=111):
                self.assertTrue(app.status_snapshot()["tv_dropped"])
                app.clients["192.168.1.210"] = {"last_seen": 0, "streams": 1, "player": True}
                self.assertFalse(app.status_snapshot()["tv_dropped"])


class DlnaTests(unittest.TestCase):
    def test_samsung_gets_dlna_streaming_flags(self):
        with patch.multiple(app, TV_VENDOR="samsung", PUBLIC_BASE_URL="http://192.0.2.15:7730"), \
                patch.object(app, "soap", return_value="") as soap, \
                patch.dict(app.state, connected=False, gen=0):
            app.start_playback("https://example.com/video.mp4")
        meta = next(c.args[1] for c in soap.call_args_list if c.args[0] == "SetAVTransportURI")
        self.assertIn("http-get:*:video/mpeg:DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=0170", meta)

    def test_panasonic_metadata_is_unchanged(self):
        with patch.multiple(app, TV_VENDOR="panasonic", PUBLIC_BASE_URL="http://192.0.2.15:7730"), \
                patch.object(app, "soap", return_value="") as soap, \
                patch.dict(app.state, connected=False, gen=0):
            app.start_playback("https://example.com/video.mp4")
        meta = next(c.args[1] for c in soap.call_args_list if c.args[0] == "SetAVTransportURI")
        self.assertIn('http-get:*:video/mpeg:*"', meta)

    def test_head_answers_dlna_content_features_request(self):
        handler = object.__new__(app.Handler)
        handler.path = app.STREAM_PATH
        handler.headers = {"getcontentFeatures.dlna.org": "1"}
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.do_HEAD()
        headers = dict(c.args for c in handler.send_header.call_args_list)
        self.assertEqual(headers["contentFeatures.dlna.org"], app.DLNA_FEATURES)
        self.assertEqual(headers["transferMode.dlna.org"], "Streaming")


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.saved_clients = app.clients.copy()
        self.network = patch.multiple(app, TV_CONTROL_URL="http://tv.test/control",
                                      TV_EVENT_URL="http://tv.test/events", PUBLIC_BASE_URL="http://server.test:7730")
        self.network.start()
        self.addCleanup(self.network.stop)
        self.saved_power = app.tv_power.copy()
        self.addCleanup(app.tv_power.update, self.saved_power)
        app.tv_power.update(state="unknown", expires=0, sid=None, retry_at=0)
        app.clients.clear()
        self.addCleanup(app.clients.update, self.saved_clients)
        self.addCleanup(app.clients.clear)

    def test_tv_responding_does_not_prove_screen_power(self):
        with patch.object(app, "tv_state", return_value="PLAYING"):
            status = app.status_snapshot()
        self.assertTrue(status["tv"]["reachable"])
        self.assertEqual(status["tv"]["power"], "unknown")
        self.assertEqual(status["tv_state"], "PLAYING")

    def test_unreachable_tv_has_unknown_power(self):
        with patch.object(app, "tv_state", side_effect=TimeoutError), \
                patch.object(app, "tv_reachable", return_value=False):
            status = app.status_snapshot()
        self.assertFalse(status["tv"]["reachable"])
        self.assertEqual(status["tv"]["power"], "unknown")

    def test_reachable_tv_with_unavailable_control(self):
        with patch.object(app, "tv_state", side_effect=RuntimeError), \
                patch.object(app, "tv_reachable", return_value=True):
            status = app.status_snapshot()
        self.assertTrue(status["tv"]["reachable"])
        self.assertIsNone(status["tv_state"])
        self.assertEqual(status["tv"]["power"], "unknown")

    def test_clients_expire_but_active_stream_remains_connected(self):
        app.clients.update({
            "192.168.1.10": {"last_seen": 10, "streams": 0, "player": False},
            "192.168.1.210": {"last_seen": 10, "streams": 1, "player": True},
        })
        with patch.object(app, "tv_state", return_value="STOPPED"), \
                patch.object(app.time, "time", return_value=60):
            clients = app.status_snapshot()["clients"]
        self.assertFalse(clients[0]["connected"])
        self.assertTrue(clients[1]["connected"])

    def test_stream_disconnect_is_recorded(self):
        handler = object.__new__(app.Handler)
        handler.client_address = ("192.168.1.210", 12345)
        handler._touch_client(1)
        handler._touch_client(-1)
        self.assertEqual(app.clients["192.168.1.210"]["streams"], 0)
        self.assertTrue(app.clients["192.168.1.210"]["player"])

    def test_reported_screen_off_does_not_prove_standby(self):
        handler = object.__new__(app.Handler)
        payload = b'<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0"><e:property><X_ScreenState>off</X_ScreenState></e:property></e:propertyset>'
        handler.path = app.TV_EVENT_PATH
        handler.headers = {"Content-Length": str(len(payload))}
        handler.rfile = io.BytesIO(payload)
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        app.tv_power.update(expires=app.time.time() + 300)
        handler.do_NOTIFY()
        with patch.object(app, "tv_state", return_value="STOPPED"):
            status = app.status_snapshot()
        self.assertEqual(status["tv"]["power"], "unknown")
        self.assertEqual(status["tv"]["reported_screen_state"], "off")
        handler.send_response.assert_called_once_with(200)

    def test_expired_power_is_unknown(self):
        app.tv_power.update(state="on", expires=1)
        with patch.object(app, "tv_state", return_value="STOPPED"):
            self.assertEqual(app.status_snapshot()["tv"]["power"], "unknown")

    def test_subscription_uses_public_callback_and_renews(self):
        response = Mock()
        response.headers = {"SID": "uuid:tv-test", "TIMEOUT": "Second-300"}
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.object(app.urllib.request, "urlopen", return_value=response) as request:
            app.renew_tv_subscription()
            first = request.call_args.args[0]
            self.assertEqual(first.method, "SUBSCRIBE")
            self.assertEqual(first.get_header("Callback"), f"<{app.PUBLIC_BASE_URL}{app.TV_EVENT_PATH}>")
            self.assertEqual(app.tv_power["sid"], "uuid:tv-test")
            app.tv_power["expires"] = app.time.time() + 30
            app.renew_tv_subscription()
            renewal = request.call_args.args[0]
            self.assertEqual(renewal.get_header("Sid"), "uuid:tv-test")
            self.assertIsNone(renewal.get_header("Callback"))

    def test_failed_subscription_retries_later(self):
        with patch.object(app.urllib.request, "urlopen", side_effect=TimeoutError) as request:
            app.renew_tv_subscription()
            app.renew_tv_subscription()
        request.assert_called_once()
        self.assertEqual(app.tv_power["state"], "unknown")


if __name__ == "__main__":
    unittest.main()
