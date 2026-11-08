from concurrent.futures import ThreadPoolExecutor
import os
import queue
import selectors
import signal
import subprocess
import threading
import time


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


class Source:
    def __init__(self, process, processes, directory, preview, clock=None):
        self.process = process
        self.processes = processes
        self.directory = directory
        self.preview = preview
        self.clock = clock
        self.tail = b""

    def read(self):
        data = os.read(self.process.stdout.fileno(), 188 * 128)
        if not data:
            return None
        data = self.tail + data
        length = len(data) // 188 * 188
        self.tail = data[length:]
        return data[:length]

    def close(self):
        for process in reversed(self.processes):
            stop_process(process)
        for process in self.processes:
            if process.stdout and not process.stdout.closed:
                process.stdout.close()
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
                        self.publish(None, welcome.preview)
                    settings = layout
                    generation = version
                    if url:
                        pending = executor.submit(self.make_source, url, layout)
                if pending and pending.done():
                    try:
                        media = pending.result()
                        sources[media] = url
                        pump.add(media)
                    except Exception:
                        self.finished(generation, url, True)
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
                            self.publish(None, welcome.preview)
                        elif source is media:
                            failed = source.process.wait() != 0
                            remove(media)
                            media = None
                            current = welcome
                            self.publish(None, welcome.preview)
                            self.finished(generation, url, failed)
                        else:
                            raise RuntimeError("Вітальний канал перервався")
                        continue
                    if source is media and data and current is not media:
                        remove(old)
                        old = None
                        current = media
                        self.publish(url, media.preview)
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
