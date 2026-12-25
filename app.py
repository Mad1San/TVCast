import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime, timezone as dt_timezone
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from tvcast.buffer import Prefetch
from tvcast.journal import Journal
from tvcast.links import Links
from tvcast.network import Discovery
from tvcast.media_source import validate_source, http_options, is_master, is_media_url, quality_options, resolve_page
from tvcast.playout import ContinuousStream, Source, Stability, stop_process

TV_CONTROL_URL = None
TV_EVENT_URL = None
TV_VENDOR = None
TV_NAME = None
PUBLIC_BASE_URL = None
PORT = int(os.environ.get("PORT", "7730"))
DATA = Path(__file__).with_name(".runtime")
discovery = Discovery(os.environ.get("TVCAST_HOST") or socket.gethostname(), DATA / "tv.json", PORT)

STREAM_PATH = "/stream.ts"
STREAM_MIME = "video/mpeg"
DLNA_FEATURES = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
YT_FMT = "bv*[vcodec^=avc1][protocol^=m3u8]+ba[protocol^=m3u8]/bv*[vcodec^=avc1]+ba[acodec^=mp4a]/bv*+ba/b"
YT_FMT_HIGH = "bv*[protocol^=m3u8][dynamic_range=SDR]+ba[protocol^=m3u8]/bv*[dynamic_range=SDR]+ba/bv*+ba/b"
READ_AHEAD = ["-readrate", "1", "-readrate_initial_burst", "6", "-readrate_catchup", "1.5"]
HWACCEL = ["-hwaccel", "videotoolbox"] if sys.platform == "darwin" else []
LAYOUT_FILE = DATA / "layout.json"
DEFAULT_LAYOUT = {"scale": 95, "x": 0, "y": 0}
QUALITY_FILE = DATA / "quality.json"
QUALITIES = (2160, 1440, 1080, 720, 480, 360)
ASSETS = Path(__file__).with_name("assets")

state = {"connected": False, "url": None, "source": None, "active_url": None, "queue": [], "gen": 0,
         "busy": False, "preview": None, "error": None, "start": 0, "since": None, "paused": False, "media": {}, "stats": None,
         "stream_lost": 0}
state_lock = threading.Lock()
layout_apply_lock = threading.Lock()
clients = {}
buffers = {}
journal = Journal()
links = Links()
STARTED_AT = time.time()
STREAM_GRACE = 10
TV_EVENT_PATH = "/api/tv-events/" + secrets.token_urlsafe(18)
tv_power = {"state": "unknown", "sid": None, "expires": 0, "retry_at": 0}

PAGE = Path(__file__).with_name("tvcast").joinpath("index.html").read_text(encoding="utf-8")


def validate_layout(settings):
    if not isinstance(settings, dict):
        raise ValueError("Невірні налаштування зображення")
    result = {}
    for key, minimum, maximum in (("scale", 25, 150), ("x", -960, 960), ("y", -540, 540)):
        value = settings.get(key)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{key}: потрібне ціле число від {minimum} до {maximum}")
        result[key] = value
    return result


def load_layout():
    try:
        return validate_layout(json.loads(LAYOUT_FILE.read_text()))
    except (OSError, ValueError):
        return DEFAULT_LAYOUT.copy()


layout = load_layout()


def validate_quality(height):
    if height is not None and (type(height) is not int or height not in QUALITIES):
        raise ValueError("Невідома якість")
    return height


def load_quality():
    try:
        return validate_quality(json.loads(QUALITY_FILE.read_text()).get("height"))
    except (OSError, ValueError, AttributeError):
        return None


quality = {"height": load_quality()}


def fit_filter(width, height):
    return (f"scale=w='trunc(min({width},{height}*dar)/2)*2':"
            f"h='trunc(min({height},{width}/dar)/2)*2',setsar=1")


def picture_filter(settings):
    width = 1920 * settings["scale"] // 100
    height = 1080 * settings["scale"] // 100
    x, y = settings["x"], settings["y"]
    return (f"{fit_filter(width, height)},"
            f"pad=w='max(iw,1920)+{2 * abs(x)}':h='max(ih,1080)+{2 * abs(y)}':"
            f"x='(ow-iw)/2+({x})':y='(oh-ih)/2+({y})':color=black,"
            "crop=1920:1080:(iw-ow)/2:(ih-oh)/2")


def stream_output(settings, preview, audio, prefix="", synced=False):
    filters = (f"[0:v:0]{prefix}setpts=PTS-STARTPTS,fps=60,split=2[content][thumb];[content]{picture_filter(settings)}[screen];"
               f"[thumb]fps=1,{fit_filter(480, 270)}[preview]")
    return ["-filter_complex", filters, "-map", "[screen]", "-map", audio,
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-crf", "21",
            "-threads", "4", "-pix_fmt", "yuv420p", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            "-af", ("" if synced else "asetpts=PTS-STARTPTS,") + "aresample=async=1:first_pts=0", "-shortest", "-mpegts_flags", "+initial_discontinuity",
            "-muxdelay", "0", "-f", "mpegts", "pipe:1",
            "-map", "[preview]", "-c:v", "mjpeg", "-threads", "1", "-q:v", "4",
            "-f", "image2", "-update", "1", "-atomic_writing", "1", str(preview)]


def refresh_network(force=False):
    global TV_CONTROL_URL, TV_EVENT_URL, TV_VENDOR, TV_NAME, PUBLIC_BASE_URL
    network = discovery.refresh(force=force)
    tv = network.get("tv") or {}
    with state_lock:
        previous = (TV_CONTROL_URL, TV_EVENT_URL, PUBLIC_BASE_URL)
        TV_CONTROL_URL = tv.get("control_url")
        TV_EVENT_URL = tv.get("event_url")
        TV_VENDOR = tv.get("vendor")
        TV_NAME = tv.get("name")
        PUBLIC_BASE_URL = network["public_base_url"]
        if previous != (TV_CONTROL_URL, TV_EVENT_URL, PUBLIC_BASE_URL):
            tv_power.update(state="unknown", sid=None, expires=0, retry_at=0)


def tv_reachable():
    if not TV_CONTROL_URL:
        return False
    address = urlsplit(TV_CONTROL_URL)
    try:
        with socket.create_connection((address.hostname, address.port or 80), timeout=1):
            return True
    except OSError:
        return False


def soap(action, body, timeout=10):
    if not TV_CONTROL_URL:
        raise RuntimeError("Телевізор ще не знайдено в мережі")
    envelope = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">{body}</u:{action}></s:Body>'
        '</s:Envelope>'
    )
    req = urllib.request.Request(
        TV_CONTROL_URL,
        data=envelope.encode(),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"',
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode()


def tv_state(timeout=10):
    body = soap("GetTransportInfo", "<InstanceID>0</InstanceID>", timeout=timeout)
    return re.search(r"CurrentTransportState>([A-Z_]+)<", body).group(1)


def current_link():
    url, source = state["url"], state["source"] or {}
    if source.get("url") != url:
        source = {}
    return {"url": url, "kind": source.get("kind", "auto"), "headers": source.get("headers", {}),
            "page_url": source.get("page_url")} if url else None


def stream_dropped():
    return (state["connected"] and not state["busy"] and not any(c["streams"] for c in clients.values())
            and time.monotonic() - state["stream_lost"] > STREAM_GRACE)


def status_snapshot():
    tv_address = urlsplit(TV_CONTROL_URL or "")
    server_address = urlsplit(PUBLIC_BASE_URL or "")
    try:
        transport = tv_state(timeout=2)
        reachable = True
    except Exception:
        transport = None
        reachable = tv_reachable()
    now = time.time()
    with state_lock:
        screen_state = tv_power["state"] if reachable and tv_power["expires"] > now else "unknown"
        return {
            "url": state["url"], "tv_state": transport,
            "source_title": (state["source"] or {}).get("title"), "link": current_link(),
            "connected": state["connected"],
            "mode": "disconnected" if not state["connected"] else "welcome" if not state["url"] else
                    "media" if state["active_url"] == state["url"] else "loading",
            "error": state["error"],
            "duration": state["media"].get("duration") if state["media"].get("url") == state["url"] else None,
            "position": round(state["start"] + (time.monotonic() - state["since"] if state["since"] else 0), 1),
            "paused": state["paused"],
            "quality": quality["height"],
            "stability": state["stats"].snapshot() if state["connected"] and state["stats"] else None,
            "tv_dropped": stream_dropped(),
            "timezone": os.environ.get("TZ", "Europe/Berlin"),
            "queue": [{key: entry.get(key) for key in ("id", "title", "url")} for entry in state["queue"]],
            "busy": state["busy"],
            "layout": layout.copy(),
            "uptime": max(0, int(now - STARTED_AT)),
            "server": {"host": server_address.hostname, "url": PUBLIC_BASE_URL},
            "tv": {"host": tv_address.hostname, "name": TV_NAME, "control_url": TV_CONTROL_URL,
                   "reachable": reachable,
                   "power": "on" if screen_state == "on" else "unknown",
                   "reported_screen_state": screen_state},
            "clients": [
                {"ip": ip, "connected": entry["streams"] > 0 or now - entry["last_seen"] < 20,
                 "streams": entry["streams"], "player": entry["player"],
                 "last_seen_seconds": max(0, int(now - entry["last_seen"]))}
                for ip, entry in sorted(clients.items())
            ],
        }


def renew_tv_subscription():
    if not TV_EVENT_URL or not PUBLIC_BASE_URL:
        return
    now = time.time()
    with state_lock:
        if tv_power["retry_at"] > now or tv_power["expires"] > now + 60:
            return
        sid = tv_power["sid"] if tv_power["expires"] > now else None
        if not sid:
            tv_power["state"] = "unknown"
    headers = {"TIMEOUT": "Second-300"}
    if sid:
        headers["SID"] = sid
    else:
        headers.update({"CALLBACK": f"<{PUBLIC_BASE_URL}{TV_EVENT_PATH}>", "NT": "upnp:event"})
    request = urllib.request.Request(
        TV_EVENT_URL, headers=headers, method="SUBSCRIBE",
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            sid = response.headers["SID"]
            if not sid:
                raise ValueError("missing subscription SID")
            duration = re.fullmatch(r"Second-(\d+)", response.headers.get("TIMEOUT", ""), re.I)
            with state_lock:
                tv_power.update(sid=sid, expires=now + (int(duration[1]) if duration else 300))
    except Exception:
        with state_lock:
            tv_power.update(state="unknown", sid=None, expires=0, retry_at=now + 30)


def is_youtube(url):
    return urlsplit(url).hostname in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
                                      "youtube-nocookie.com", "www.youtube-nocookie.com")


def is_twitch(url):
    return urlsplit(url).hostname in ("twitch.tv", "www.twitch.tv", "m.twitch.tv", "go.twitch.tv")


def is_playlist(url):
    if not is_youtube(url):
        return False
    address = urlsplit(url)
    query = parse_qs(address.query)
    return bool(query.get("list")) and not (query.get("v") or address.hostname == "youtu.be"
        or address.path.startswith(("/embed/", "/shorts/", "/live/")))


def expand_playlist(url):
    out = subprocess.run(
        ["yt-dlp", "-J", "--flat-playlist", "--remote-components", "ejs:github", url],
        capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        raise RuntimeError((out.stderr.strip().splitlines() or ["yt-dlp failed"])[-1])
    entries = json.loads(out.stdout).get("entries") or []
    return [{"url": f"https://www.youtube.com/watch?v={e['id']}", "title": e.get("title") or ""} for e in entries if e.get("id")]


def expand_source(source):
    if not is_playlist(source["url"]):
        return [source]
    entries = expand_playlist(source["url"])
    if not entries:
        raise RuntimeError("плейлист порожній або недоступний")
    return entries


def queue_entries(*sources):
    return [{**source, "id": secrets.token_hex(4)} for source in sources]


def advance_queue():
    """Call with state_lock held."""
    entry = state["queue"].pop(0) if state["queue"] else None
    state.update(source=entry, url=entry and entry["url"], active_url=None, start=0, since=None, paused=False, error=None)
    state["gen"] += 1


def is_page(url, options):
    kind = options.get("kind", "auto")
    return kind == "page" or (kind == "auto" and urlsplit(url).scheme in ("http", "https") and not is_media_url(url))


def ytdlp_track(url, fmt, headers=None, height=None):
    cmd = ["yt-dlp", "-q", "-o", "-", "--no-playlist", "--remote-components", "ejs:github", "-f", fmt, *quality_options(height)]
    for name, value in (headers or {}).items():
        cmd += ["--add-headers", f"{name}:{value}"]
    return subprocess.Popen(cmd + [url], stdout=subprocess.PIPE, start_new_session=True)


def local_now():
    try:
        return datetime.now(ZoneInfo(os.environ.get("TZ", "Europe/Berlin")))
    except Exception:
        return datetime.now(dt_timezone.utc)


def update_clock(source):
    if not source.clock:
        return
    now = local_now()
    weekdays = ("Понеділок", "Вівторок", "Середа", "Четвер", "П’ятниця", "Субота", "Неділя")
    months = ("січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня", "листопада", "грудня")
    values = (now.strftime("%H:%M"), f"{weekdays[now.weekday()]}, {now.day} {months[now.month - 1]}")
    for path, text in zip(source.clock, values):
        temporary = path.with_suffix(".tmp")
        temporary.write_text(text)
        temporary.replace(path)


def buffered(url, headers, duration, closers):
    try:
        prefetch = Prefetch(url, headers, duration)
    except Exception:
        return url, headers
    token = secrets.token_urlsafe(18)
    buffers[token] = prefetch

    def close():
        buffers.pop(token, None)
        prefetch.close()
    closers.append(close)
    return f"http://127.0.0.1:{PORT}/buffer/{token}", {}


def make_source(url, settings):
    with state_lock:
        source = state["source"] or {}
        options = source.copy() if source.get("url") == url else {}
        start = state["start"] if state["url"] == url else 0
        paused = bool(url) and state["url"] == url and state["paused"]
        cached = state["media"] if state["media"].get("url") == url else {}
        height = quality["height"]
    headers = options.get("headers", {})
    directory = tempfile.TemporaryDirectory()
    tmp = Path(directory.name)
    processes = []
    closers = []
    input_stream = None
    prefix = ""
    synced = False
    clock = None
    try:
        if not url:
            inputs = ["-re", "-stream_loop", "-1", "-i", str(ASSETS / "welcome.mp4"),
                      "-re", "-stream_loop", "-1", "-i", str(ASSETS / "lofi.m4a")]
            audio_map = "1:a:0"
            clock = (tmp / "time.txt", tmp / "date.txt")
            prefix = (f"drawtext=font='Helvetica':textfile='{clock[0]}':reload=1:x=130:y=110:"
                      "fontsize=82:fontcolor=0xf3eee4:shadowcolor=black@0.25:shadowx=2:shadowy=2,"
                      f"drawtext=font='Helvetica':textfile='{clock[1]}':reload=1:x=134:y=215:"
                      "fontsize=24:fontcolor=white@0.72,")
            placeholder = Source(None, [], directory, None, clock)
            update_clock(placeholder)
        elif is_twitch(url):
            track = ytdlp_track(url, "best[vcodec^=avc1]/best", headers, height)
            processes.append(track)
            input_stream = track.stdout
            inputs = ["-re", *HWACCEL, "-i", "pipe:0"]
            audio_map = "0:a:0"
            journal.add("info", "Вибрано шлях", source.get("title"), url, "Twitch → yt-dlp")
        else:
            requested = url
            extracted = None
            audio_url = None
            audio_headers = {}
            route = "сторінка → yt-dlp" if is_page(url, options) else \
                "загальний HLS-плейлист → yt-dlp" if is_master(url, headers) else "напряму в ffmpeg"
            if route != "напряму в ffmpeg":
                extracted = (cached.get("resolved") if cached.get("height") == height else None) or \
                    resolve_page(url, headers, (YT_FMT_HIGH if (height or 0) > 1080 else YT_FMT) if is_youtube(url) else "b/bv+ba", height)
                url, headers = extracted["url"], extracted["headers"]
                audio_url, audio_headers = extracted["audio_url"], extracted["audio_headers"]
            title = source.get("title") or (extracted or {}).get("title")
            if title and not source.get("title"):
                with state_lock:
                    if state["url"] == requested:
                        state["source"] = {"url": requested, "headers": {}, **(state["source"] or {}), "title": title}
            if not cached or cached.get("height") != height:
                details = [f"Шлях: {route}"]
                if extracted:
                    details += [f"Якість: {extracted['height']}p"] if extracted.get("height") else []
                    details += [f"Відео: {url}", f"Звук: {audio_url or 'разом із відео'}"]
                journal.add("info", "Вибрано шлях", title, requested, "\n".join(details))
            duration = (extracted or {}).get("duration") or cached.get("duration")
            if (extracted or {}).get("protocol") in ("http", "https"):
                url, headers = buffered(url, headers, duration, closers)
            if audio_url and not paused and extracted.get("audio_protocol") in ("http", "https"):
                audio_url, audio_headers = buffered(audio_url, audio_headers, duration, closers)
            seek = ["-ss", str(round(start, 3))] if start >= 0.001 else []
            inputs = READ_AHEAD + http_options(headers, url) + HWACCEL + seek + ["-i", url]
            if paused:
                inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                audio_map = "1:a:0"
                prefix = "loop=loop=-1:size=1:start=0,setpts=N/FRAME_RATE/TB,realtime,"
            elif audio_url:
                # Separate live playlists can open on different segments; only their shared clock tells the offset.
                synced = not duration and all((extracted.get(key) or "").startswith("m3u8") for key in ("protocol", "audio_protocol"))
                inputs += READ_AHEAD + http_options(audio_headers, audio_url) + seek + (["-isync", "0"] if synced else []) + ["-i", audio_url]
                audio_map = "1:a:0"
            else:
                probe = subprocess.run([
                    "ffprobe", "-v", "error", *http_options(headers, url), "-show_entries", "stream=codec_type:format=duration",
                    "-of", "json", url,
                ], capture_output=True, timeout=10, check=True)
                info = json.loads(probe.stdout)
                has_audio = any(s["codec_type"] == "audio" for s in info["streams"])
                duration = duration or float(info.get("format", {}).get("duration") or 0)
                audio_map = "0:a:0"
                if not has_audio:
                    inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                    audio_map = "1:a:0"
            with state_lock:
                if state["url"] == requested:
                    state["media"] = {"url": requested, "duration": duration or None, "resolved": extracted, "height": height}
        preview = tmp / "preview.jpg"
        command = (["ffmpeg", "-loglevel", "error", "-nostats", "-progress", "pipe:2", "-stats_period", "1"]
                   + inputs + stream_output(settings, preview, audio_map, prefix, synced))
        process = subprocess.Popen(command, stdin=input_stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
        processes.append(process)
        if input_stream:
            input_stream.close()
        return Source(process, processes, directory, str(preview), clock, Stability(process.stderr), closers)
    except Exception:
        for process in reversed(processes):
            stop_process(process)
        for close in closers:
            close()
        directory.cleanup()
        raise


def channel_snapshot():
    with state_lock:
        return state["connected"], state["url"], state["gen"], layout.copy()


def publish_source(url, source):
    with state_lock:
        if state["connected"]:
            if url and state["active_url"] != url:
                journal.add("ok", "В ефірі", (state["source"] or {}).get("title"), url, link=current_link())
            state["active_url"] = url
            state["preview"] = source.preview
            state["stats"] = source.stats
            state["since"] = time.monotonic() if url and not state["paused"] else None


def source_finished(generation, url, failed):
    with state_lock:
        if state["connected"] and state["gen"] == generation and state["url"] == url:
            journal.add("error" if failed else "info", "Збій джерела" if failed else "Джерело завершилось",
                        (state["source"] or {}).get("title"), url, failed, current_link())
            advance_queue()
            if failed:
                state["error"] = "Джерело недоступне. " + ("Вмикаємо наступне з черги." if state["url"] else "Повертаємо вітальний екран.")


def start_playback(url):
    with state_lock:
        connected = state["connected"]
        state["url"] = url
        state["active_url"] = None
        state["start"] = 0
        state["since"] = None
        state["paused"] = False
        state["gen"] += 1
        gen = state["gen"]
        state["error"] = None
        if connected:
            return
        state["connected"] = True
        state["stream_lost"] = time.monotonic()
        state["busy"] = True
    stream_url = f"{PUBLIC_BASE_URL}{STREAM_PATH}?g={gen}"
    features = DLNA_FEATURES if TV_VENDOR == "samsung" else "*"
    meta = (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1"><dc:title>TVCast</dc:title>'
        '<upnp:class>object.item.videoItem</upnp:class>'
        f'<res protocolInfo="http-get:*:{STREAM_MIME}:{features}">{stream_url}</res></item></DIDL-Lite>'
    )
    try:
        try:
            soap("Stop", "<InstanceID>0</InstanceID>")
        except Exception:
            pass
        soap(
            "SetAVTransportURI",
            f"<InstanceID>0</InstanceID><CurrentURI>{stream_url}</CurrentURI>"
            f"<CurrentURIMetaData>{escape(meta)}</CurrentURIMetaData>",
        )
        for attempt in range(5):
            try:
                soap("Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
                break
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(1)
    except Exception:
        with state_lock:
            state["connected"] = False
        raise
    finally:
        with state_lock:
            state["busy"] = False


def title_twitch(source):
    if not source["title"] and is_twitch(source["url"]):
        source["title"] = "Twitch: " + urlsplit(source["url"]).path.strip("/")


def cast(url, source=None):
    source = source or {"url": url, "title": ""}
    title_twitch(source)
    page = source.get("page_url")
    journal.add("info", "Надіслано в TVCast", source["title"], url, f"Сторінка: {page}" if page else "")
    with state_lock:
        if not state["connected"]:
            raise RuntimeError("Спершу підключіться до телевізора")
    refresh_network(force=True)
    if not TV_CONTROL_URL or not PUBLIC_BASE_URL:
        raise RuntimeError("Телевізор ще не знайдено в мережі")
    first, *rest = expand_source(source)
    with state_lock:
        state["source"] = first
        state["queue"] = queue_entries(*rest) + state["queue"]
    start_playback(first["url"])


def enqueue(source):
    title_twitch(source)
    entries = queue_entries(*expand_source(source))
    with state_lock:
        if not state["connected"]:
            raise RuntimeError("Спершу підключіться до телевізора")
        state["queue"] += entries
        if not state["url"]:
            advance_queue()
    journal.add("info", "Додано в чергу", source["title"], source["url"])


def play_next():
    with state_lock:
        if not state["connected"] or not state["queue"]:
            raise RuntimeError("Черга порожня")
        advance_queue()


def remove_from_queue(entry_id):
    with state_lock:
        state["queue"] = [entry for entry in state["queue"] if entry["id"] != entry_id]


def clear_queue():
    with state_lock:
        state["queue"] = []


def connect():
    with state_lock:
        if state["connected"]:
            return
    refresh_network(force=True)
    if not TV_CONTROL_URL or not PUBLIC_BASE_URL:
        raise RuntimeError("Телевізор ще не знайдено в мережі")
    start_playback(None)
    journal.add("ok", "Телевізор підключено", TV_NAME)


def seek(position):
    with state_lock:
        duration = state["media"].get("duration") if state["media"].get("url") == state["url"] else None
        if not state["active_url"] or not duration:
            raise RuntimeError("Це джерело не можна перемотати")
        state["start"] = max(0, min(float(position), duration - 1))
        state["since"] = None
        state["gen"] += 1


def pause(paused):
    if type(paused) is not bool:
        raise ValueError("Некоректний стан паузи")
    with state_lock:
        duration = state["media"].get("duration") if state["media"].get("url") == state["url"] else None
        if not state["connected"] or not state["url"] or state["active_url"] != state["url"] or not duration:
            raise RuntimeError("Це джерело не можна поставити на паузу")
        if state["paused"] == paused:
            return
        if state["since"] is not None:
            state["start"] = min(duration - 1, state["start"] + time.monotonic() - state["since"])
        state["since"] = None
        state["paused"] = paused
        state["gen"] += 1


def set_quality(height):
    height = validate_quality(height)
    QUALITY_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = QUALITY_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps({"height": height}))
    temporary.replace(QUALITY_FILE)
    with state_lock:
        if quality["height"] == height:
            return
        quality["height"] = height
        url = state["url"]
        source = state["source"] or {}
        resolved = state["media"].get("url") == url and state["media"].get("resolved")
        if not state["connected"] or not url or not (
                is_twitch(url) or resolved or is_page(url, source if source.get("url") == url else {})):
            return
        duration = state["media"].get("duration") if state["media"].get("url") == url else None
        if duration and state["since"] is not None:
            state["start"] = min(duration - 1, state["start"] + time.monotonic() - state["since"])
        state["since"] = None
        state["gen"] += 1


def stop_media():
    with state_lock:
        state["queue"] = []
        state["source"] = None
        if not state["connected"]:
            return
    journal.add("info", "Повернення на заставку")
    start_playback(None)


def disconnect():
    journal.add("info", "Телевізор відключено")
    with state_lock:
        state.update(connected=False, url=None, source=None, active_url=None, queue=[], preview=None, error=None,
                     paused=False, start=0, since=None, stats=None)
        state["gen"] += 1
    soap("Stop", "<InstanceID>0</InstanceID>")


def monitor():
    dropped = False
    while True:
        try:
            refresh_network()
        except (OSError, ValueError):
            pass
        renew_tv_subscription()
        with state_lock:
            was, dropped = dropped, stream_dropped()
            connected = state["connected"]
        if dropped and not was:
            journal.add("error", "Телевізор не отримує потік", TV_NAME)
        elif was and not dropped and connected:
            journal.add("ok", "Телевізор знову отримує потік", TV_NAME)
        time.sleep(3)


class Handler(BaseHTTPRequestHandler):
    def _touch_client(self, stream_delta=0):
        ip = self.client_address[0]
        with state_lock:
            entry = clients.setdefault(ip, {"last_seen": 0, "streams": 0, "player": False})
            entry["last_seen"] = time.time()
            entry["streams"] += stream_delta
            entry["player"] = entry["player"] or stream_delta > 0

    def _json(self, code, payload):
        if code >= 400 and getattr(self, "command", None) == "POST":
            journal.add("error", "Команду відхилено", detail=f"{urlsplit(self.path).path}: {payload['error']}")
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == STREAM_PATH:
            return self._stream()
        if path == "/":
            self._touch_client()
            data = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        if path in ("/assets/welcome.png", "/assets/welcome.mp4"):
            data = (ASSETS / path.rsplit("/", 1)[-1]).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4" if path.endswith(".mp4") else "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            return self.wfile.write(data)
        if path.startswith("/buffer/"):
            return self._buffer(buffers.get(path.removeprefix("/buffer/")))
        if path == "/api/status":
            self._touch_client()
            return self._json(200, status_snapshot())
        if path == "/api/links":
            return self._json(200, {"links": links.snapshot()})
        if path == "/api/journal":
            return self._json(200, {"entries": journal.snapshot()})
        if path == "/api/preview.jpg":
            with state_lock:
                preview = state["preview"]
            try:
                data = Path(preview).read_bytes() if preview else None
            except FileNotFoundError:
                data = None
            if not data:
                return self._json(404, {"error": "Кадр ще недоступний"})
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(data)
        self._json(404, {"error": "not found"})

    def _buffer(self, prefetch):
        if not prefetch or self.client_address[0] != "127.0.0.1":
            return self._json(404, {"error": "not found"})
        requested = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        start = int(requested[1]) if requested else 0
        end = min(int(requested[2]), prefetch.size - 1) if requested and requested[2] else prefetch.size - 1
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{prefetch.size}")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        self.send_response(206 if requested else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if requested:
            self.send_header("Content-Range", f"bytes {start}-{end}/{prefetch.size}")
        self.end_headers()
        try:
            for piece in prefetch.stream(start, end):
                self.wfile.write(piece)
        except Exception:
            self.close_connection = True

    def do_HEAD(self):
        if urlsplit(self.path).path != STREAM_PATH:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", STREAM_MIME)
        self.send_header("Accept-Ranges", "none")
        self._dlna_headers()
        self.end_headers()

    def _dlna_headers(self):
        if self.headers.get("getcontentFeatures.dlna.org") == "1":
            self.send_header("contentFeatures.dlna.org", DLNA_FEATURES)
            self.send_header("transferMode.dlna.org", "Streaming")

    def do_NOTIFY(self):
        if self.path != TV_EVENT_PATH:
            return self.send_error(404)
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 65536:
                return self.send_error(400)
            root = ET.fromstring(self.rfile.read(length))
        except (ValueError, ET.ParseError):
            return self.send_error(400)
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] == "X_ScreenState" and element.text in ("on", "off"):
                with state_lock:
                    tv_power["state"] = element.text
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        path = urlsplit(self.path).path
        if path in ("/api/connect", "/api/disconnect"):
            try:
                (connect if path == "/api/connect" else disconnect)()
            except Exception as exc:
                return self._json(502, {"error": str(exc)})
            return self._json(200, {"ok": True})
        if path == "/api/layout":
            try:
                settings = validate_layout(body)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            with layout_apply_lock:
                with state_lock:
                    if state["busy"]:
                        return self._json(409, {"error": "Зачекайте завершення запуску ефіру"})
                    active_url = state["url"]
                    connected = state["connected"]
                try:
                    LAYOUT_FILE.parent.mkdir(parents=True, exist_ok=True)
                    temporary = LAYOUT_FILE.with_suffix(".tmp")
                    temporary.write_text(json.dumps(settings))
                    temporary.replace(LAYOUT_FILE)
                    with state_lock:
                        layout.update(settings)
                    if connected:
                        start_playback(active_url)
                except Exception as exc:
                    return self._json(502, {"error": str(exc)})
            return self._json(200, {"ok": True, "layout": settings, "applied": connected})
        if path in ("/api/cast", "/api/queue"):
            try:
                source = validate_source(body)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            try:
                cast(source["url"], source) if path == "/api/cast" else enqueue(source)
            except Exception as exc:
                return self._json(502, {"error": str(exc)})
            return self._json(200, {"ok": True})
        if path == "/api/queue/next":
            try:
                play_next()
            except RuntimeError as exc:
                return self._json(409, {"error": str(exc)})
            return self._json(200, {"ok": True})
        if path == "/api/queue/delete":
            remove_from_queue(body.get("id"))
            return self._json(200, {"ok": True})
        if path == "/api/queue/clear":
            clear_queue()
            return self._json(200, {"ok": True})
        if path == "/api/pause":
            try:
                pause(body.get("paused"))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            except RuntimeError as exc:
                return self._json(409, {"error": str(exc)})
            return self._json(200, {"ok": True})
        if path == "/api/seek":
            try:
                seek(body.get("position"))
            except (TypeError, ValueError):
                return self._json(400, {"error": "Некоректна позиція"})
            except RuntimeError as exc:
                return self._json(409, {"error": str(exc)})
            return self._json(200, {"ok": True})
        if path == "/api/quality":
            try:
                set_quality(body.get("height"))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(200, {"ok": True})
        if path in ("/api/links", "/api/links/delete"):
            try:
                links.save(body) if path == "/api/links" else links.delete(body.get("url"))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            except OSError as exc:
                return self._json(500, {"error": f"Не вдалося зберегти: {exc}"})
            return self._json(200, {"ok": True})
        if path == "/api/journal/clear":
            journal.clear()
            return self._json(200, {"ok": True})
        if path == "/api/stop":
            stop_media()
            return self._json(200, {"ok": True})
        self._json(404, {"error": "not found"})

    def _stream(self):
        with state_lock:
            connected = state["connected"]
        if not connected:
            return self._json(404, {"error": "Спершу підключіться до телевізора"})
        self.send_response(200)
        self.send_header("Content-Type", STREAM_MIME)
        self._dlna_headers()
        self.end_headers()
        channel = ContinuousStream(channel_snapshot, make_source, source_finished, publish_source, update_clock)
        self._touch_client(1)
        try:
            while chunk := channel.read():
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._touch_client(-1)
            channel.close()
            with state_lock:
                if channel.error:
                    journal.add("error", "Канал зупинився", detail=channel.error)
                    state["error"] = str(channel.error)
                    state["connected"] = False
                if not any(c["streams"] for c in clients.values()):
                    state["preview"] = None
                    state["stats"] = None
                    state["stream_lost"] = time.monotonic()

    def log_message(self, fmt, *args):
        print(self.address_string(), fmt % args, flush=True)


if __name__ == "__main__":
    journal.open(DATA / "journal.json")
    links.open(DATA / "links.json")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=monitor, daemon=True).start()
    server.serve_forever()
