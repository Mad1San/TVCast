import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

EXTENSION = Path(__file__).resolve().parents[1]
calls = []
channel = {"connected":False, "mode":"disconnected", "url":None, "error":None}
private_cookie_seen = False


class Handler(BaseHTTPRequestHandler):
    def reply(self, body, mime="text/html", code=200):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        global private_cookie_seen
        path = urlsplit(self.path).path
        port = self.server.server_port
        if path == "/watch":
            html = f'''<!doctype html><title>Multiple players test</title>
            <h1>Test videos</h1><video id="other" width="120" height="80" preload="metadata" src="/other.mp4"></video>
            <iframe width="700" height="400" src="http://localhost:{port}/player"></iframe>'''
            return self.reply(html.encode())
        if path == "/player":
            html = f'''<!doctype html><title>Embedded player</title><video width="640" height="360" autoplay muted loop id="video"></video>
            <script>
            (async()=>{{
              await fetch('http://127.0.0.1:{port}/master.m3u8?token=signed');
              const bytes=await (await fetch('/chunk.m4s')).arrayBuffer();
              const media=new MediaSource();const video=document.getElementById('video');video.src=URL.createObjectURL(media);
              media.addEventListener('sourceopen',()=>{{
                const buffer=media.addSourceBuffer('video/webm; codecs="vp8"');
                buffer.addEventListener('updateend',()=>{{media.endOfStream();video.play();}},{{once:true}});
                buffer.appendBuffer(bytes);
              }},{{once:true}});
            }})();
            </script>'''
            return self.reply(html.encode())
        if path == "/master.m3u8":
            return self.reply(b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000\nstream.m3u8\n", "application/vnd.apple.mpegurl")
        if path == "/audio.m3u8":
            return self.reply(b'#EXTM3U\n#EXT-X-MAP:URI="/audio-init"\n#EXTINF:4,\n1.m4s\n#EXTINF:4,\n2.m4s\n', "application/vnd.apple.mpegurl")
        if path == "/audio-init":
            return self.reply((self.server.directory / "audio.mp4").read_bytes(), "application/octet-stream")
        if path == "/blank":
            return self.reply(b"<!doctype html><title>Empty page</title><p>No video</p>")
        if path in ("/chunk.m4s", "/other.mp4"):
            if self.headers.get("Cookie"): private_cookie_seen = True
            asset = self.server.directory / ("sample.webm" if path.endswith("m4s") else "sample.mp4")
            return self.reply(asset.read_bytes(), "application/octet-stream" if path.endswith("m4s") else "video/mp4")
        if path == "/api/status":
            return self.reply(json.dumps(channel).encode(), "application/json")
        self.reply(b"Not found", code=404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        calls.append((self.path, body))
        if self.path == "/api/connect": channel.update(connected=True, mode="welcome")
        if self.path == "/api/cast": channel.update(mode="media", url=body["url"])
        self.reply(b'{"ok":true}', "application/json")

    def log_message(self, *_): pass


with tempfile.TemporaryDirectory() as directory:
    directory = Path(directory)
    for codec, extension in (("libvpx", "webm"), ("libx264", "mp4")):
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:size=320x180:rate=25",
            "-t", "3", "-c:v", codec, "-b:v", "150k", str(directory / f"sample.{extension}"),
        ], check=True, timeout=20)
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine", "-t", "1", "-c:a", "aac",
        "-movflags", "+empty_moov+default_base_moof+frag_keyframe", str(directory / "audio.mp4"),
    ], check=True, timeout=20)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.directory = directory
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    errors = []
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(directory / "profile"), channel="chromium", headless=True,
                args=[f"--disable-extensions-except={EXTENSION}", f"--load-extension={EXTENSION}"],
            )
            worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
            extension_id = worker.url.split("/")[2]
            worker.evaluate("server => chrome.storage.local.set({server})", base)
            context.add_cookies([{"name":"session","value":"private","url":base}])
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(base + "/watch")
            page.reload()
            frame = page.frame(url=f"http://localhost:{server.server_port}/player")
            frame.wait_for_function("document.getElementById('video').readyState >= 2 && !document.getElementById('video').paused")
            page.evaluate("history.pushState({}, '', '/watch?channel=5')")
            page.wait_for_timeout(300)
            frame.evaluate("fetch('/audio.m3u8').then(response => response.text())")
            page.wait_for_timeout(300)
            cdp = context.new_cdp_session(page)
            with context.expect_page() as pending:
                cdp.send("Target.createTarget", {"url":f"chrome-extension://{extension_id}/popup.html", "background":True})
            popup = pending.value
            popup.on("pageerror", lambda error: errors.append(str(error)))
            popup.locator('#send:enabled').wait_for()
            rows = popup.locator('.source')
            assert rows.count() >= 2, popup.locator('body').inner_text()
            selected = popup.locator('input[name=source]:checked').input_value()
            assert '/master.m3u8?token=signed' in selected, selected
            audio = rows.filter(has=popup.locator('input[value$="/audio.m3u8"]'))
            assert 'Лише звук' in audio.inner_text(), audio.inner_text()
            popup.locator('#send').click()
            popup.locator('#message').filter(has_text='вже у вашому ефірі').wait_for()
            assert [path for path, _ in calls] == ['/api/connect','/api/cast'], calls
            source = calls[-1][1]
            assert source['kind'] == 'media'
            assert source['url'] == base + '/master.m3u8?token=signed'
            assert source['headers']['Origin'] == f'http://localhost:{server.server_port}', source
            assert source['headers']['Referer'].startswith(f'http://localhost:{server.server_port}/'), source
            assert not any(name.lower() in ('cookie','authorization') for name in source['headers'])
            popup.locator(f'input[value="{base}/other.mp4"]').check()
            popup.locator('#send').click()
            popup.locator('#send:enabled').wait_for()
            assert calls[-1][1]['url'] == base + '/other.mp4', calls[-1]
            popup.locator('#enqueue').click()
            popup.locator('#message').filter(has_text='Додано в чергу').wait_for()
            assert calls[-1][0] == '/api/queue' and calls[-1][1]['url'] == base + '/other.mp4', calls[-1]
            assert private_cookie_seen
            assert not any(name.lower() == 'cookie' for name in calls[-1][1]['headers'])
            popup.set_viewport_size({'width':380,'height':600})
            popup.screenshot(path='/tmp/tvcast-extension-popup.png')
            page.goto(base + '/blank')
            popup.locator('#scan').click()
            popup.locator('#count').filter(has_text='0').wait_for()
            assert not errors, errors
            context.close()
    finally:
        server.shutdown()
        server.server_close()
print('Chrome extension: iframe/blob detection, real network observation, required headers, auto-connect, manual selection and cookie exclusion: OK')
