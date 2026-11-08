import json
import re
import subprocess
from urllib.parse import urlsplit, urlunsplit

HEADER_NAMES = {"referer":"Referer", "origin":"Origin", "user-agent":"User-Agent"}


def http_url(value):
    if not isinstance(value, str):
        raise ValueError("Вкажіть HTTP або HTTPS адресу відео")
    address = urlsplit(value.strip())
    if address.scheme not in ("http", "https") or not address.hostname or address.username or address.password:
        raise ValueError("Потрібне HTTP/HTTPS джерело. Blob-адресу може відкрити лише її вкладка браузера")
    if any(ord(char) < 32 for char in value):
        raise ValueError("Некоректна адреса відео")
    return urlunsplit(address._replace(fragment=""))


def clean_headers(values, strict=True):
    if not isinstance(values, dict):
        raise ValueError("Некоректні заголовки джерела")
    headers = {}
    for key, value in values.items():
        name = HEADER_NAMES.get(key.lower())
        if not name:
            if strict:
                raise ValueError(f"Непідтримуваний заголовок: {key}")
            continue
        if not isinstance(value, str) or len(value) > 8192 or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError(f"Некоректний заголовок: {name}")
        headers[name] = value
    return headers


def validate_source(body):
    if not isinstance(body, dict):
        raise ValueError("Некоректне джерело відео")
    url = http_url(body.get("url"))
    kind = body.get("kind", "auto")
    if kind not in ("auto", "page", "media"):
        raise ValueError("Невідомий тип джерела")
    headers = clean_headers(body.get("headers", {}))
    page = http_url(body["page_url"]) if body.get("page_url") else None
    if page:
        headers.setdefault("Referer", page)
    return {"url":url, "kind":kind, "headers":headers, "page_url":page,
            "title":str(body.get("title", ""))[:500]}


def http_options(headers):
    if not headers:
        return []
    return ["-headers", "".join(f"{name}: {value}\r\n" for name, value in headers.items())]


def is_media_url(url):
    return bool(re.search(r"\.(?:m3u8|mpd|mp4|webm|mov|mkv|m4v|avi|ogv|ts)$", urlsplit(url).path, re.I))


def resolve_page(url, headers, fmt="b/bv+ba"):
    command = ["yt-dlp", "-q", "-J", "--no-playlist", "--remote-components", "ejs:github", "-f", fmt]
    for name, value in headers.items():
        command += ["--add-headers", f"{name}:{value}"]
    result = subprocess.run(command + [url], capture_output=True, text=True, timeout=45)
    if result.returncode:
        error = (result.stderr.strip().splitlines() or ["Не вдалося знайти відео на сторінці"])[-1]
        raise RuntimeError(error)
    info = json.loads(result.stdout)
    if info.get("has_drm"):
        raise RuntimeError("Це джерело захищене DRM і не може відтворюватися сервером")
    formats = info.get("requested_formats") or [info]
    video = next((item for item in formats if item.get("vcodec") != "none"), formats[0])
    audio = next((item for item in formats if item.get("vcodec") == "none" and item.get("acodec") != "none"), None)
    common = {**headers, **clean_headers(info.get("http_headers") or {}, strict=False)}
    return {"url":http_url(video["url"]), "audio_url":http_url(audio["url"]) if audio else None,
            "headers":{**common, **clean_headers(video.get("http_headers") or {}, strict=False)},
            "audio_headers":{**common, **clean_headers((audio or {}).get("http_headers") or {}, strict=False)},
            "duration":None if info.get("is_live") else info.get("duration")}
