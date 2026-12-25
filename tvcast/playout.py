from collections import deque
from concurrent.futures import ThreadPoolExecutor
import os
import queue
import re
import selectors
import signal
import subprocess
import sys
import threading
import time

from .journal import describe


def stop_process(process):
    if process.poll() is not None:
        return

    def terminate_group():
        try:
            if os.name == "posix" and os.getpgid(process.pid) == process.pid:
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def kill_group():
        try:
            if os.name == "posix" and os.getpgid(process.pid) == process.pid:
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except (ProcessLookupError, PermissionError, OSError):
            pass

    terminate_group()
    try:
        process.wait(timeout=0.25)
        return
    except subprocess.TimeoutExpired:
        pass
    kill_group()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


class _SelectorPump:
    def __init__(self):
        self.selector = selectors.DefaultSelector()

    def add(self, source):
        self.selector.register(source.process.stdout, selectors.EVENT_READ, source)

    def remove(self, source):
        try:
            self.selector.unregister(source.process.stdout)
        except (KeyError, ValueError):
            pass

    def poll(self, timeout):
        return [(key.data, key.data.read()) for key, _ in self.selector.select(timeout)]

    def close(self):
        self.selector.close()


class _ThreadPump:
    def __init__(self):
        self.items = queue.Queue(maxsize=64)
        self.readers = {}

    def add(self, source):
        reader = threading.Thread(target=self._read, args=(source,), daemon=True)
        self.readers[source] = reader
        reader.start()

    def _read(self, source):
        try:
            while True:
                data = source.read()
                if data is None:
                    break
                self.items.put((source, data))
        except (OSError, ValueError):
            pass
        self.items.put((source, None))

    def remove(self, source):
        self.readers.pop(source, None)

    def poll(self, timeout):
        try:
            first = self.items.get(timeout=timeout)
        except queue.Empty:
            return []
        result = [first]
        while True:
            try:
                result.append(self.items.get_nowait())
            except queue.Empty:
                break
        return result

    def close(self):
        pass


def _make_pump():
    if os.name == "nt" or os.environ.get("TVCAST_PUMP") == "threads":
        return _ThreadPump()
    return _SelectorPump()


WARMUP_BLOCKS = 3


class Stability:
    """Per-second realtime speed of an ffmpeg run, parsed from `-progress pipe:2`; other stderr lines pass through.
    The first seconds are skipped: encoder warm-up dips below realtime without visible lag."""
    def __init__(self, stream):
        self.samples = deque(maxlen=60)
        self.errors = deque(maxlen=4)
        self.thread = threading.Thread(target=self.watch, args=(stream,), daemon=True)
        self.thread.start()

    def watch(self, stream):
        block, last, blocks = {}, None, 0
        with stream:
            for raw in stream:
                line = raw.decode(errors="replace")
                key, separator, value = line.strip().partition("=")
                if not separator or not re.fullmatch(r"[a-z0-9_]+", key):
                    sys.stderr.write(line)
                    self.errors.append(line.strip())
                    continue
                block[key] = value
                if key != "progress":
                    continue
                now = time.monotonic()
                blocks += 1
                if block.get("out_time_us", "").isdigit():
                    position = int(block["out_time_us"]) / 1e6
                    if last and now > last[0] and blocks > WARMUP_BLOCKS:
                        self.samples.append((position - last[1]) / (now - last[0]))
                    last = (now, position)
                block = {}

    def snapshot(self):
        samples = list(self.samples)
        if not samples:
            return None
        recent = samples[-5:]
        return {"speed": round(sum(recent) / len(recent), 2), "stalls": sum(sample < 0.8 for sample in samples),
                "samples": [round(sample, 2) for sample in samples]}


class Source:
    def __init__(self, process, processes, directory, preview, clock=None, stats=None, closers=()):
        self.process = process
        self.processes = processes
        self.directory = directory
        self.preview = preview
        self.clock = clock
        self.stats = stats
        self.closers = closers
        self.tail = b""

    def read(self):
        data = os.read(self.process.stdout.fileno(), 188 * 128)
        if not data:
            return None
        data = self.tail + data
        length = len(data) // 188 * 188
        self.tail = data[length:]
        return data[:length]

    def failure(self):
        code = self.process.wait()
        if not code:
            return None
        if self.stats:
            self.stats.thread.join(timeout=1)
        return "\n".join(self.stats.errors if self.stats else ()) or f"ffmpeg завершився з кодом {code}"

    def close(self):
        for process in reversed(self.processes):
            stop_process(process)
        for process in self.processes:
            if process.stdout and not process.stdout.closed:
                process.stdout.close()
        for close in self.closers:
            close()
        self.directory.cleanup()


class ContinuousStream:
    def __init__(self, snapshot, make_source, finished, publish, update_clock):
        self.snapshot = snapshot
        self.make_source = make_source
        self.finished = finished
        self.publish = publish
        self.update_clock = update_clock
        self.stopped = threading.Event()
        self.error = None
        self.process = subprocess.Popen([
            "ffmpeg", "-loglevel", "error", "-fflags", "+genpts+discardcorrupt",
            "-dts_delta_threshold", "0.1", "-probesize", "32768", "-analyzeduration", "1000000",
            "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
            "-mpegts_flags", "+resend_headers", "-muxdelay", "0", "-f", "mpegts", "pipe:1",
        ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
        self.thread = threading.Thread(target=self.feed, daemon=True)
        self.thread.start()

    def feed(self):
        sources = {}
        welcome = media = current = old = None
        generation = -1
        settings = None
        next_clock = 0
        executor = ThreadPoolExecutor(max_workers=1)
        pending = None

        def discard(future):
            if not future.cancelled():
                try:
                    future.result().close()
                except Exception:
                    pass

        pump = _make_pump()
        try:
            def remove(source):
                if source:
                    pump.remove(source)
                    sources.pop(source, None)
                    source.close()

            def add(url, layout):
                source = self.make_source(url, layout)
                sources[source] = url
                pump.add(source)
                return source

            while not self.stopped.is_set():
                connected, url, version, layout = self.snapshot()
                if not connected:
                    break
                if version != generation:
                    if pending:
                        pending.add_done_callback(discard)
                        pending = None
                    keep = current if url and current is not welcome and sources.get(current) == url else None
                    for source in (old, media):
                        if source is not keep:
                            remove(source)
                    old, media = keep, None
                    if settings != layout or not welcome:
                        remove(welcome)
                        welcome = add(None, layout)
                    if not old:
                        current = welcome
                        self.publish(None, welcome)
                    settings = layout
                    generation = version
                    if url:
                        pending = executor.submit(self.make_source, url, layout)
                if pending and pending.done():
                    try:
                        media = pending.result()
                        sources[media] = url
                        pump.add(media)
                    except Exception as exc:
                        self.finished(generation, url, describe(exc))
                    pending = None
                if time.monotonic() >= next_clock:
                    self.update_clock(welcome)
                    next_clock = time.monotonic() + 1
                for source, data in pump.poll(0.1):
                    if source not in sources:
                        continue
                    if data is None:
                        if source is old:
                            remove(old)
                            old = None
                            current = welcome
                            self.publish(None, welcome)
                        elif source is media:
                            failed = source.failure()
                            remove(media)
                            media = None
                            current = welcome
                            self.publish(None, welcome)
                            self.finished(generation, url, failed)
                        else:
                            raise RuntimeError("Вітальний канал перервався")
                        continue
                    if source is media and data and current is not media:
                        remove(old)
                        old = None
                        current = media
                        self.publish(url, media)
                    if data and source is current:
                        self.process.stdin.write(data)
                        self.process.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        except Exception as exc:
            self.error = exc
        finally:
            for source in list(sources):
                source.close()
            pump.close()
            if pending:
                pending.add_done_callback(discard)
            executor.shutdown(wait=False, cancel_futures=True)
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def read(self):
        return self.process.stdout.read1(65536)

    def close(self):
        self.stopped.set()
        stop_process(self.process)
        self.thread.join(timeout=5)
        self.process.stdout.close()
