from collections import deque
import json
import re
import threading
import time

LIMIT = 300


def redact(text):
    """Signed stream addresses carry access tokens in the query string."""
    return re.sub(r"(https?://[^\s?'\"]+)\?[^\s'\"]*", r"\1?…", str(text))


def describe(exc):
    stderr = getattr(exc, "stderr", None) or ""
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    return "\n".join(stderr.strip().splitlines()[-4:]) or str(exc) or type(exc).__name__


class Journal:
    def __init__(self):
        self.path = None
        self.entries = deque(maxlen=LIMIT)
        self.lock = threading.Lock()

    def open(self, path):
        self.path = path
        try:
            self.entries.extend(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass

    def add(self, level, event, title="", url="", detail="", link=None):
        """The TV opens several connections at once and each resolves the source, so quick repeats are merged."""
        entry = {"time": time.time(), "level": level, "event": event, "title": title or "",
                 "url": redact(url or ""), "detail": redact(detail or "")[:2000], "link": link}
        with self.lock:
            last = self.entries[-1] if self.entries else None
            if last and entry["time"] - last["time"] < 15 and all(last[key] == entry[key] for key in ("event", "title", "url")):
                self.entries.pop()
            self.entries.append(entry)
            self.save()

    def clear(self):
        with self.lock:
            self.entries.clear()
            self.save()

    def snapshot(self):
        with self.lock:
            return list(reversed(self.entries))

    def save(self):
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(list(self.entries), ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
        except OSError:
            pass
