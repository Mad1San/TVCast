import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import app


class PictureTests(unittest.TestCase):
    def frame_bounds(self, size, settings, sar="1"):
        result = subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=red:size={size},setsar={sar}",
            "-vf", app.picture_filter(settings), "-frames:v", "1", "-pix_fmt", "rgb24",
            "-f", "rawvideo", "pipe:1",
        ], capture_output=True, check=True, timeout=15)
        pixels = result.stdout
        self.assertEqual(len(pixels), 1920 * 1080 * 3)

        def red(x, y):
            offset = (y * 1920 + x) * 3
            r, g, b = pixels[offset:offset + 3]
            return r > 150 and g < 50 and b < 50

        xs = [x for x in range(1920) if red(x, 540 + settings["y"])]
        ys = [y for y in range(1080) if red(960 + settings["x"], y)]
        self.assertLess(max(pixels[:3]), 10)
        return min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1

    def test_widescreen_fits_with_safe_black_border(self):
        x, y, width, height = self.frame_bounds("320x180", {"scale": 95, "x": 0, "y": 0})
        self.assertAlmostEqual(x, 48, delta=2)
        self.assertAlmostEqual(y, 27, delta=2)
        self.assertEqual((width, height), (1824, 1026))

    def test_portrait_keeps_its_aspect_ratio(self):
        x, y, width, height = self.frame_bounds("180x320", {"scale": 95, "x": 0, "y": 0})
        self.assertAlmostEqual(width / height, 9 / 16, delta=.003)
        self.assertGreater(x, 600)
        self.assertGreater(y, 20)

    def test_non_square_pixels_keep_display_aspect_ratio(self):
        _, _, width, height = self.frame_bounds("720x576", {"scale": 95, "x": 0, "y": 0}, "16/15")
        self.assertAlmostEqual(width / height, 4 / 3, delta=.003)

    def test_size_and_position_change_pixels(self):
        x, y, width, height = self.frame_bounds("320x180", {"scale": 50, "x": 120, "y": -60})
        self.assertEqual((x, y, width, height), (600, 210, 960, 540))

    def test_zoom_and_negative_position_are_valid(self):
        result = subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180",
            "-vf", app.picture_filter({"scale": 150, "x": -960, "y": -540}),
            "-frames:v", "1", "-f", "null", "-",
        ], capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode())


class LayoutApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file_patch = patch.object(app, "LAYOUT_FILE", Path(self.tmp.name) / "layout.json")
        self.file_patch.start()
        self.addCleanup(self.file_patch.stop)
        saved_layout = app.layout.copy()
        saved_state = app.state.copy()
        saved_clients = app.clients.copy()
        self.addCleanup(app.clients.update, saved_clients)
        self.addCleanup(app.clients.clear)
        self.addCleanup(app.state.update, saved_state)
        self.addCleanup(app.layout.update, saved_layout)
        app.clients.clear()
        app.state.update(connected=False, url=None, busy=False)
        self.handler = object.__new__(app.Handler)
        self.handler.path = "/api/layout"
        self.handler._json = Mock()

    def submit(self, settings):
        data = json.dumps(settings).encode()
        self.handler.rfile = io.BytesIO(data)
        self.handler.headers = {"Content-Length": str(len(data))}
        self.handler.do_POST()

    def test_layout_is_saved_without_starting_an_idle_tv(self):
        settings = {"scale": 90, "x": 20, "y": -10}
        with patch.object(app, "start_playback") as start:
            self.submit(settings)
        start.assert_not_called()
        self.assertEqual(app.load_layout(), settings)
        self.assertEqual(self.handler._json.call_args.args[0], 200)

    def test_applying_layout_restarts_active_source(self):
        app.state["url"] = "https://www.twitch.tv/cs2_maincast"
        app.state["connected"] = True
        app.clients["192.0.2.1"] = {"streams": 1}
        with patch.object(app, "start_playback") as start:
            self.submit({"scale": 95, "x": 0, "y": 0})
        start.assert_called_once_with("https://www.twitch.tv/cs2_maincast")

    def test_invalid_layout_does_not_change_saved_settings(self):
        for settings in ({"scale": 0, "x": 0, "y": 0}, {"scale": 100, "x": 2000, "y": 0},
                         {"scale": True, "x": 0, "y": 0}, {"scale": "95", "x": 0, "y": 0}):
            with self.subTest(settings=settings):
                self.submit(settings)
                self.assertEqual(self.handler._json.call_args.args[0], 400)
        self.assertFalse(app.LAYOUT_FILE.exists())


if __name__ == "__main__":
    unittest.main()
