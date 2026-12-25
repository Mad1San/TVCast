from pathlib import Path
import subprocess
import unittest


class WelcomeMotionTests(unittest.TestCase):
    def test_rain_still_animates_in_the_window(self):
        video = Path(__file__).parents[1] / "assets" / "welcome.mp4"
        result = subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(video), "-t", "4",
            "-vf", "fps=1/2,crop=128:96:1080:100", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
        ], capture_output=True, check=True, timeout=15)
        size = 128 * 96
        self.assertEqual(len(result.stdout), size * 2)
        self.assertNotEqual(result.stdout[:size], result.stdout[size:])

    def test_room_stays_fixed_across_the_animation(self):
        video = Path(__file__).parents[1] / "assets" / "welcome.mp4"
        result = subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(video),
            "-vf", "fps=1/2,crop=128:96:760:200", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
        ], capture_output=True, check=True, timeout=30)
        frame_size = 128 * 96
        frames = [result.stdout[i:i + frame_size] for i in range(0, len(result.stdout), frame_size)]
        self.assertGreaterEqual(len(frames), 8)
        reference = frames[0]
        positions = [(x, y) for y in range(12, 84, 4) for x in range(12, 116, 4)]

        def movement(frame):
            def error(offset):
                dx, dy = offset
                return sum(abs(reference[y * 128 + x] - frame[(y + dy) * 128 + x + dx]) for x, y in positions)
            return min(((x, y) for x in range(-8, 9) for y in range(-8, 9)), key=error)

        offsets = [movement(frame) for frame in frames]
        self.assertEqual(offsets, [(0, 0)] * len(frames), f"Room movement detected: {offsets}")


if __name__ == "__main__":
    unittest.main()
