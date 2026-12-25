import io
import json
from pathlib import Path
import selectors
import subprocess
import tempfile
import time
import unittest

import app
from unittest.mock import patch

from tvcast.playout import ContinuousStream, Stability


class PlayoutTests(unittest.TestCase):
    def test_one_stream_survives_video_and_return_to_welcome(self):
        saved = app.state.copy()
        self.addCleanup(app.state.update, saved)
        app.state.update(connected=True, url=None, active_url=None, queue=[], gen=0)
        with tempfile.TemporaryDirectory() as directory:
            video = str(Path(directory) / "blue.mp4")
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:size=320x180:rate=30",
                "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", video,
            ], check=True, timeout=10)
            shown = []

            def publish(url, preview):
                shown.append(url)
                app.publish_source(url, preview)

            channel = ContinuousStream(app.channel_snapshot, app.make_source, app.source_finished, publish, app.update_clock)
            chunks = []
            changed = False
            started = time.monotonic()
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(channel.process.stdout, selectors.EVENT_READ)
                    while time.monotonic() - started < 8:
                        if not changed and time.monotonic() - started > 1.5:
                            app.start_playback(video)
                            changed = True
                        for _, _ in selector.select(timeout=.1):
                            chunk = channel.read()
                            self.assertTrue(chunk, str(channel.error))
                            chunks.append(chunk)
            finally:
                channel.close()
            self.assertIn(video, shown)
            self.assertIsNone(shown[-1])
            self.assertTrue(app.state["connected"])
            self.assertIsNone(app.state["url"])
            data = b"".join(chunks)
            probe = subprocess.run([
                "ffprobe", "-v", "error", "-show_entries", "packet=stream_index,dts_time",
                "-of", "json", "-i", "pipe:0",
            ], input=data, capture_output=True, check=True, timeout=10)
            timestamps = {}
            for packet in json.loads(probe.stdout)["packets"]:
                if "dts_time" in packet:
                    timestamps.setdefault(packet["stream_index"], []).append(float(packet["dts_time"]))
            self.assertEqual(len(timestamps), 2)
            for stream in timestamps.values():
                self.assertGreater(len(stream), 60)
                self.assertTrue(all(b >= a for a, b in zip(stream, stream[1:])), stream)
            decoded = subprocess.run([
                "ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "fps=2,scale=16:9",
                "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
            ], input=data, capture_output=True, check=True, timeout=10).stdout
            frame_size = 16 * 9 * 3
            frames = [decoded[i:i + frame_size] for i in range(0, len(decoded), frame_size)]
            blue = [sum(frame[2::3]) / (16 * 9) > 150 and sum(frame[0::3]) / (16 * 9) < 30 for frame in frames]
            self.assertTrue(any(blue), "Inserted video never reached the stream")
            self.assertFalse(blue[-1], "Welcome did not return after the video")


    def test_seek_switches_media_without_welcome(self):
        saved = app.state.copy()
        self.addCleanup(app.state.update, saved)
        app.state.update(connected=True, url=None, active_url=None, queue=[], gen=0, media={})
        with tempfile.TemporaryDirectory() as directory:
            video = str(Path(directory) / "blue.mp4")
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:size=320x180:rate=30",
                "-t", "10", "-c:v", "libx264", "-pix_fmt", "yuv420p", video,
            ], check=True, timeout=10)
            shown = []

            def publish(url, preview):
                shown.append(url)
                app.publish_source(url, preview)

            channel = ContinuousStream(app.channel_snapshot, app.make_source, app.source_finished, publish, app.update_clock)
            sought = None
            started = time.monotonic()
            try:
                app.start_playback(video)
                while time.monotonic() - started < 8 and shown.count(video) < 2:
                    if not sought and app.state["active_url"] == video:
                        app.seek(6)
                        sought = time.monotonic()
                    channel.read()
                    self.assertIsNone(channel.error)
            finally:
                channel.close()
            self.assertEqual(shown[shown.index(video):], [video, video])
            self.assertEqual(app.state["start"], 6)
            self.assertAlmostEqual(app.state["media"]["duration"], 10, delta=.2)

    def test_pause_freezes_frame_and_audio_then_resumes_in_same_stream(self):
        saved = app.state.copy()
        self.addCleanup(app.state.update, saved)
        app.state.update(connected=True, url=None, active_url=None, queue=[], gen=0, media={}, paused=False)
        with tempfile.TemporaryDirectory() as directory:
            video = str(Path(directory) / "moving.mp4")
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=440", "-t", "12", "-c:v", "libx264",
                "-c:a", "aac", video,
            ], check=True, timeout=10)
            shown = []

            def publish(url, preview):
                shown.append((url, app.state["paused"], time.monotonic()))
                app.publish_source(url, preview)

            channel = ContinuousStream(app.channel_snapshot, app.make_source, app.source_finished, publish, app.update_clock)
            chunks = []
            paused_at = resumed_at = None
            position = None
            started = time.monotonic()
            try:
                app.start_playback(video)
                with selectors.DefaultSelector() as selector:
                    selector.register(channel.process.stdout, selectors.EVENT_READ)
                    while time.monotonic() - started < 12:
                        if app.state["active_url"] == video and not paused_at:
                            app.pause(True)
                            position = app.state["start"]
                            paused_at = time.monotonic()
                        frozen = next((entry[2] for entry in shown if entry[:2] == (video, True)), None)
                        if frozen and not resumed_at and time.monotonic() - frozen > 2.5:
                            self.assertEqual(app.state["start"], position)
                            self.assertIsNone(app.state["since"])
                            app.pause(False)
                            resumed_at = time.monotonic()
                        for _, _ in selector.select(timeout=.1):
                            chunk = channel.read()
                            self.assertTrue(chunk, str(channel.error))
                            chunks.append(chunk)
                        if resumed_at and app.state["since"] and time.monotonic() - app.state["since"] > 1.5:
                            break
            finally:
                channel.close()
            self.assertIsNotNone(resumed_at)
            self.assertIsNotNone(app.state["since"])
            media = [entry[:2] for entry in shown if entry[0] == video]
            self.assertEqual(media, [(video, False), (video, True), (video, False)])
            urls = [entry[0] for entry in shown]
            self.assertEqual(urls[urls.index(video):], [video, video, video])
            data = b"".join(chunks)
            decoded = subprocess.run([
                "ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "fps=4,scale=16:9",
                "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
            ], input=data, capture_output=True, check=True, timeout=10).stdout
            size = 16 * 9 * 3
            frames = [decoded[i:i + size] for i in range(0, len(decoded), size)]
            changes = [sum(abs(a - b) for a, b in zip(first, second)) / size
                       for first, second in zip(frames, frames[1:])]
            self.assertTrue(any(all(change < 2 for change in changes[i:i + 6])
                                for i in range(len(changes) - 5)), changes)
            self.assertTrue(any(change > 3 for change in changes[-4:]), changes)
            audio = subprocess.run([
                "ffmpeg", "-v", "error", "-i", "pipe:0", "-vn", "-ar", "8000", "-ac", "1",
                "-f", "s16le", "pipe:1",
            ], input=data, capture_output=True, check=True, timeout=10).stdout
            self.assertIn(bytes(8000 * 2), audio)
            self.assertGreater(len(set(audio[-8000:])), 10)


if __name__ == "__main__":
    unittest.main()


class StabilityTests(unittest.TestCase):
    def test_speed_is_measured_per_progress_block(self):
        def block(us):
            return [f"frame=1\n".encode(), f"out_time_us={us}\n".encode(), b"speed=1x\n", b"progress=continue\n"]
        lines = block(0) + block(0) + block(0) + block("N/A") + block(0) + block(1000000) + [b"Error: broken\n"] + block(1500000) + block(2250000)
        clock = iter([0, 0, 0, 0, 0, 1, 2, 3])
        with patch("tvcast.playout.time.monotonic", lambda: next(clock)), patch("tvcast.playout.sys.stderr") as stderr, \
                patch("tvcast.playout.threading.Thread") as thread:
            stats = Stability(None)
            stats.watch(io.BytesIO(b"".join(lines)))
        thread.return_value.start.assert_called_once()
        stderr.write.assert_called_once_with("Error: broken\n")
        self.assertEqual(list(stats.samples), [1.0, 0.5, 0.75])
        self.assertEqual(stats.snapshot(), {"speed": 0.75, "stalls": 2, "samples": [1.0, 0.5, 0.75]})
