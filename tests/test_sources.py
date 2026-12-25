import json
import re
import time
import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import selectors
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from tvcast.media_source import validate_source, http_options, resolve_page
import app


class SourceTests(unittest.TestCase):
    def test_signed_stream_query_is_not_a_youtube_playlist(self):
        import app
        self.assertFalse(app.is_playlist("https://cdn.example/master.m3u8?playlist=42"))
        self.assertTrue(app.is_playlist("https://www.youtube.com/playlist?list=PL123"))
        self.assertFalse(app.is_playlist("https://www.youtube.com/watch?v=S96Gsxw7rD0&list=PL123"))

    def test_existing_plain_url_requests_remain_supported(self):
        source=validate_source({"url":"https://www.twitch.tv/cs2_maincast"})
        self.assertEqual(source["kind"],"auto")
        self.assertEqual(source["headers"],{})

    def test_preserves_selected_media_url_and_required_headers(self):
        source=validate_source({"url":"https://cdn.example/video.m3u8?token=signed", "kind":"media",
            "page_url":"https://player.example/embed", "headers":{"referer":"https://player.example/embed", "Origin":"https://player.example", "User-Agent":"Chrome"}})
        self.assertEqual(source["url"],"https://cdn.example/video.m3u8?token=signed")
        self.assertEqual(source["headers"]["Referer"],"https://player.example/embed")
        self.assertIn("Origin: https://player.example\r\n",http_options(source["headers"])[1])

    def test_rejects_browser_local_urls_credentials_and_header_injection(self):
        for body in ({"url":"blob:https://example.com/id"},{"url":"file:///etc/passwd"},
                     {"url":"https://user:password@example.com/video.mp4"},
                     {"url":"https://example.com/video.mp4","headers":{"Referer":"value\r\nCookie: secret"}},
                     {"url":"https://example.com/video.mp4","headers":{"Cookie":"private"}}):
            with self.subTest(body=body),self.assertRaises(ValueError):validate_source(body)

    def test_page_extraction_can_return_separate_video_and_audio(self):
        info={"http_headers":{"User-Agent":"Extractor","Cookie":"not-forwarded"},"requested_formats":[
            {"url":"https://cdn.example/video.mp4","vcodec":"avc1","acodec":"none"},
            {"url":"https://cdn.example/audio.m4a","vcodec":"none","acodec":"mp4a"}]}
        with patch('tvcast.media_source.subprocess.run',return_value=Mock(returncode=0,stdout=json.dumps(info))) as run:
            source=resolve_page("https://player.example/embed",{"Referer":"https://example.com"})
        self.assertEqual(source["audio_url"],"https://cdn.example/audio.m4a")
        self.assertEqual(source["headers"]["User-Agent"],"Extractor")
        self.assertNotIn("Cookie",source["headers"])
        self.assertIn("--add-headers",run.call_args.args[0])


class HeaderPlaybackTests(unittest.TestCase):
    def test_headers_reach_the_hls_manifest_and_segments(self):
        requests=[]
        expected={"Referer":"https://player.example/embed", "Origin":"https://player.example", "User-Agent":"TVCast-browser-test"}
        with tempfile.TemporaryDirectory() as directory:
            manifest=Path(directory)/'stream.m3u8'
            subprocess.run([
                'ffmpeg','-v','error','-f','lavfi','-i','color=green:size=64x64:rate=25',
                '-f','lavfi','-i','sine=frequency=440','-t','2','-c:v','libx264','-g','25','-c:a','aac',
                '-f','hls','-hls_time','1','-hls_list_size','0',str(manifest),
            ],check=True,timeout=15)
            class Handler(SimpleHTTPRequestHandler):
                def do_GET(self):
                    if not all(self.headers.get(key)==value for key,value in expected.items()):
                        self.send_error(403)
                        return
                    requests.append(self.path)
                    super().do_GET()
                def log_message(self,*args):pass
            server=ThreadingHTTPServer(('127.0.0.1',0),functools.partial(Handler,directory=directory))
            worker=threading.Thread(target=server.serve_forever,daemon=True)
            worker.start()
            url=f'http://127.0.0.1:{server.server_port}/stream.m3u8?playlist=42'
            saved=app.state.copy()
            self.addCleanup(app.state.update,saved)
            app.state['source']=validate_source({'url':url,'kind':'media','headers':expected})
            source=None
            try:
                source=app.make_source(url,app.DEFAULT_LAYOUT)
                with selectors.DefaultSelector() as selector:
                    selector.register(source.process.stdout,selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=10),'No source bytes')
                    self.assertTrue(source.read(),'Encoder failed')
                self.assertTrue(any('stream.m3u8' in path for path in requests),requests)
                self.assertTrue(any('.ts' in path for path in requests),requests)
            finally:
                if source:source.close()
                server.shutdown()
                server.server_close()


    def test_master_with_separate_audio_and_fmp4_extension_plays_at_selected_quality(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            def hls(name,*args):
                subprocess.run(['ffmpeg','-v','error',*args,'-f','hls','-hls_time','1','-hls_list_size','0',
                    '-hls_segment_type','fmp4','-hls_fmp4_init_filename',f'{name}-init.hls.fmp4',
                    '-hls_segment_filename',str(root/f'{name}-%d.hls.fmp4'),str(root/f'{name}.m3u8')],check=True,timeout=15)
            hls('audio','-f','lavfi','-i','sine=frequency=440','-t','2','-c:a','aac')
            for height in (360,720):
                hls(f'v{height}','-f','lavfi','-i',f'color=green:size=640x{height}:rate=25','-t','2','-c:v','libx264','-g','25')
            (root/'live').write_text('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="uk",DEFAULT=YES,URI="audio.m3u8"\n'
                +''.join(f'#EXT-X-STREAM-INF:BANDWIDTH={height*1000},CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=640x{height},AUDIO="a"\nv{height}.m3u8\n'
                         for height in (360,720)))
            class Handler(SimpleHTTPRequestHandler):
                extensions_map={'':'application/vnd.apple.mpegurl'}
                def log_message(self,*args):pass
            server=ThreadingHTTPServer(('127.0.0.1',0),functools.partial(Handler,directory=directory))
            threading.Thread(target=server.serve_forever,daemon=True).start()
            url=f'http://127.0.0.1:{server.server_port}/live'
            saved=app.state.copy()
            self.addCleanup(app.state.update,saved)
            app.state.update(url=url,source=validate_source({'url':url,'kind':'media'}),start=0,paused=False,media={})
            source=None
            try:
                with patch.dict(app.quality,{'height':720}):
                    source=app.make_source(url,app.DEFAULT_LAYOUT)
                resolved=app.state['media']['resolved']
                self.assertTrue(resolved['url'].endswith('/v720.m3u8'),resolved['url'])
                self.assertTrue(resolved['audio_url'].endswith('/audio.m3u8'),resolved['audio_url'])
                with selectors.DefaultSelector() as selector:
                    selector.register(source.process.stdout,selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=10),'No source bytes')
                    self.assertTrue(source.read(),'Encoder failed')
            finally:
                if source:source.close()
                server.shutdown()
                server.server_close()

    def test_live_audio_playlist_that_moved_ahead_stays_in_sync_with_video(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            marker="between(t,5,6)"
            for name,args in (
                ('v',['-f','lavfi','-i',f"color=black:size=320x180:rate=25,drawbox=color=white:t=fill:enable='{marker}'",'-c:v','libx264','-g','50','-sc_threshold','0']),
                ('a',['-f','lavfi','-i',f"sine=frequency=1000,volume=0:enable='not({marker})'",'-c:a','aac'])):
                subprocess.run(['ffmpeg','-v','error',*args,'-t','12','-f','hls','-hls_time','2','-hls_list_size','0',
                    '-hls_segment_filename',str(root/f'{name}%d.ts'),str(root/f'{name}-full.m3u8')],check=True,timeout=20)
            for name,first in (('v',0),('a',1)):
                (root/f'{name}.m3u8').write_text(f'#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:{first}\n'
                    +''.join(f'#EXTINF:2.0,\n{name}{n}.ts\n' for n in range(first,first+3)))
            class Handler(SimpleHTTPRequestHandler):
                def log_message(self,*args):pass
            server=ThreadingHTTPServer(('127.0.0.1',0),functools.partial(Handler,directory=directory))
            threading.Thread(target=server.serve_forever,daemon=True).start()
            base=f'http://127.0.0.1:{server.server_port}'
            resolved={'url':f'{base}/v.m3u8','audio_url':f'{base}/a.m3u8','headers':{},'audio_headers':{},
                      'protocol':'m3u8_native','audio_protocol':'m3u8_native','duration':None}
            url=f'{base}/page'
            saved=app.state.copy()
            self.addCleanup(app.state.update,saved)
            app.state.update(url=url,source=validate_source({'url':url,'kind':'page'}),start=0,paused=False,media={})
            source=None
            try:
                with patch.object(app,'resolve_page',return_value=resolved):
                    source=app.make_source(url,app.DEFAULT_LAYOUT)
                output=b''
                deadline=time.monotonic()+7
                with selectors.DefaultSelector() as selector:
                    selector.register(source.process.stdout,selectors.EVENT_READ)
                    while time.monotonic()<deadline:
                        if selector.select(timeout=.2):
                            data=source.read()
                            if data is None:break
                            output+=data
            finally:
                if source:source.close()
                server.shutdown()
                server.server_close()
            log=subprocess.run(['ffmpeg','-hide_banner','-i','pipe:0','-vf','blackdetect=d=0.2:pix_th=0.3','-af','silencedetect=n=-40dB:d=0.2','-f','null','-'],
                input=output,capture_output=True,timeout=20).stderr.decode()
            flash=float(re.search(r'black_end:([\d.]+)',log)[1])
            beep=float(re.search(r'silence_end: ([\d.]+)',log)[1])
            self.assertAlmostEqual(flash,beep,delta=.2)

    def test_direct_media_reports_duration_and_starts_at_offset(self):
        with tempfile.TemporaryDirectory() as directory:
            video=str(Path(directory)/'clip.mp4')
            subprocess.run([
                'ffmpeg','-v','error','-f','lavfi','-i','color=red:size=64x64:rate=25',
                '-f','lavfi','-i','sine=frequency=440','-t','4','-c:v','libx264','-c:a','aac',video,
            ],check=True,timeout=15)
            saved=app.state.copy()
            self.addCleanup(app.state.update,saved)
            app.state.update(url=video,source=None,start=2,media={})
            popen=subprocess.Popen
            with patch.object(app.subprocess,'Popen',side_effect=popen) as spawn:
                source=app.make_source(video,app.DEFAULT_LAYOUT)
            try:
                command=spawn.call_args.args[0]
                self.assertEqual(command[command.index('-i')-2:command.index('-i')],['-ss','2'])
                self.assertAlmostEqual(app.state['media']['duration'],4,delta=.2)
                with selectors.DefaultSelector() as selector:
                    selector.register(source.process.stdout,selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=10),'No source bytes')
                    self.assertTrue(source.read(),'Encoder failed')
            finally:
                source.close()


if __name__=="__main__":unittest.main()
