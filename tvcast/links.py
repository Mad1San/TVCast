import json
import threading

from .media_source import validate_source

LIMIT = 200


def identity(item):
    """Site streams get a new address every time, so saving again from the same page replaces the old one."""
    return item.get("page_url") or item["url"]


class Links:
    def __init__(self):
        self.path = None
        self.items = []
        self.lock = threading.Lock()

    def open(self, path):
        self.path = path
        try:
            self.items = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass

    def snapshot(self):
        with self.lock:
            return list(self.items)

    def save(self, body):
        source = validate_source(body)
        name = body.get("name")
        name = (name.strip() if isinstance(name, str) else "")[:200] or identity(source).split("://", 1)[1]
        item = {"name": name, **{key: source[key] for key in ("url", "kind", "headers", "page_url")}}
        with self.lock:
            others = [other for other in self.items if identity(other) != identity(item)]
            if len(others) >= LIMIT:
                raise ValueError(f"Можна зберегти не більше {LIMIT} посилань")
            self.write([item, *others])

    def delete(self, url):
        with self.lock:
            self.write([item for item in self.items if item["url"] != url])

    def write(self, items):
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
        self.items = items
