import assert from 'node:assert/strict';
import test from 'node:test';
import {mediaType, providerURL, buildCandidates, playlistRole, trackRole, rankSources} from '../media.mjs';

test('recognizes manifests and files with signed query strings and MIME-only sources', () => {
  assert.equal(mediaType('https://cdn.example/playlist.m3u8?token=abc'), 'hls');
  assert.equal(mediaType('https://cdn.example/dash.mpd?token=abc'), 'dash');
  assert.equal(mediaType('https://cdn.example/download?id=42', 'video/mp4'), 'video');
  assert.equal(mediaType('https://cdn.example/live?id=42', 'application/vnd.apple.mpegurl'), 'hls');
  assert.equal(mediaType('https://cdn.example/audio.mp4', 'audio/mp4'), null);
  assert.equal(mediaType('https://cdn.example/clip.webm'), 'video');
  assert.equal(mediaType('blob:https://example.com/123'), null);
  assert.equal(mediaType('https://cdn.example/segment-001.ts', 'video/mp2t'), null);
  assert.equal(mediaType('https://cdn.example/chunk-001.m4s'), null);
  assert.equal(mediaType('https://example.com/api?url=movie.m3u8'), null);
});

test('provider adapters use stable page URLs including embedded players', () => {
  assert.equal(providerURL('https://www.youtube.com/watch?v=S96Gsxw7rD0&t=30').url,
    'https://www.youtube.com/watch?v=S96Gsxw7rD0');
  assert.equal(providerURL('https://www.youtube-nocookie.com/embed/S96Gsxw7rD0').url,
    'https://www.youtube.com/watch?v=S96Gsxw7rD0');
  assert.equal(providerURL('https://player.twitch.tv/?channel=cs2_maincast&parent=example.com').url,
    'https://www.twitch.tv/cs2_maincast');
  assert.equal(providerURL('https://www.twitch.tv/cs2_maincast').url,
    'https://www.twitch.tv/cs2_maincast');
  assert.equal(providerURL('https://youtube.com.evil.example/watch?v=S96Gsxw7rD0'), null);
});

test('active blob player selects its HLS rather than an unrelated video advertisement', () => {
  const tab = {url:'https://liveam.tv/uk/plusplus.html',title:'ПлюсПлюс'};
  const frames = [{frameId:7,result:{url:'https://embed.megogo.net/player',title:'Плеєр',
    videos:[{sources:['blob:https://embed.megogo.net/123'],playing:true,visible:true,area:400000}],resources:[],iframes:[]}}];
  const network = [
    {url:'https://ads.example/ad.mp4',kind:'video',frameId:2,time:1000},
    {url:'https://cdn.example/live/master.m3u8?token=secret',kind:'hls',frameId:7,time:1000,
      headers:{Referer:'https://embed.megogo.net/player',Origin:'https://embed.megogo.net'}},
  ];
  const candidates = buildCandidates(tab,frames,network,1000);
  assert.equal(candidates[0].url,network[1].url);
  assert.equal(candidates[0].headers.Referer,'https://embed.megogo.net/player');
  assert.equal(candidates[0].kind,'media');
});

test('merges duplicate DOM and network sources without losing request headers', () => {
  const url='https://cdn.example/movie.mp4';
  const frames=[{frameId:0,result:{url:'https://example.com/watch',videos:[{sources:[url],playing:true,visible:true,area:200000}],resources:[url],iframes:[]}}];
  const candidates=buildCandidates({url:'https://example.com/watch',title:'Відео'},frames,[{url,kind:'video',frameId:0,headers:{Referer:'https://example.com/'}}]);
  const matches=candidates.filter(candidate=>candidate.url===url);
  assert.equal(matches.length,1);
  assert.equal(matches[0].headers.Referer,'https://example.com/');
});

test('prefers a YouTube page to expiring or separate googlevideo tracks', () => {
  const candidates=buildCandidates({url:'https://www.youtube.com/watch?v=S96Gsxw7rD0',title:'Video'},[],[
    {url:'https://r1.googlevideo.com/videoplayback?id=1',kind:'video',frameId:0},
  ]);
  assert.equal(candidates[0].url,'https://www.youtube.com/watch?v=S96Gsxw7rD0');
});

test('never sends blob URLs or recommends a DRM player as an ordinary source', () => {
  const frames=[{frameId:1,result:{url:'https://player.example/embed',videos:[{sources:['blob:https://player.example/123'],playing:true,visible:true,encrypted:true}],resources:[],iframes:[]}}];
  const candidates=buildCandidates({url:'https://example.com'},frames,[{url:'https://cdn.example/drm.mpd',kind:'dash',frameId:1}]);
  assert.ok(candidates.every(candidate=>!candidate.url.startsWith('blob:')));
  assert.ok(candidates.find(candidate=>candidate.url.endsWith('drm.mpd')).blocked);
});

test('does not reuse a previous document video after navigation', () => {
  const frames=[{frameId:0,documentId:'new',result:{url:'https://example.com/new',videos:[],resources:[],iframes:[]}}];
  const candidates=buildCandidates({url:'https://example.com/new'},frames,[
    {url:'https://cdn.example/old.m3u8',kind:'hls',frameId:0,documentId:'old'},
  ]);
  assert.equal(candidates.length,0);
});

const live = [{frameId:0,result:{url:'https://tv.example/live',videos:[{sources:['blob:https://tv.example/1'],playing:true,visible:true,area:400000}],resources:[],iframes:[]}}];
const hls = (name,time,more = {}) => ({url:`https://hls.example/${name}`,kind:'hls',frameId:0,time,...more});
const ranked = (frames,network,roles) => rankSources(
  buildCandidates({url:'https://tv.example/live'},frames,network,60000),new Map(Object.entries(roles))).map(source => source.url);

test('reads the role of a playlist from its content', () => {
  assert.equal(playlistRole('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8'),'master');
  assert.equal(playlistRole('#EXTM3U\n#EXTINF:4,\n1.ts\n#EXTINF:4,\n2.ts'),'stream');
  assert.equal(playlistRole('#EXTM3U\n#EXTINF:4,\n1.aac?t=1\n#EXTINF:4,\n2.aac?t=2'),'audio');
  assert.equal(playlistRole('#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:30, no desc\nhttps://hls.example/empty.ts\n'),'dead');
  assert.equal(playlistRole('#EXTM3U\n#EXTINF:30,\nmovie.ts\n#EXT-X-ENDLIST'),'stream');
  assert.equal(playlistRole('<html>403</html>'),null);
});

test('reads the tracks of an MP4 init segment', () => {
  const handler = type => `hdlr${'\0'.repeat(8)}${type}`;
  assert.equal(trackRole(handler('soun')),'audio');
  assert.equal(trackRole(handler('vide')),'video');
  assert.equal(trackRole(handler('vide') + handler('soun')),'stream');
  assert.equal(trackRole(''),'stream');
});

test('keeps every source but orders master, muxed, video-only, audio-only, dead', () => {
  const [master,stream,video,audio,dead] = ['a','b','c','d','e'].map(name => `https://hls.example/${name}`);
  const network = ['a','b','c','d','e'].map((name,index) => hls(name,40000 + index * 5000));
  const urls = ranked(live,network,{[master]:'master',[stream]:'stream',[video]:'video',[audio]:'audio',[dead]:'dead'});
  assert.deepEqual(urls.filter(url => url.startsWith('https://hls.')),[master,stream,video,audio,dead]);
  assert.deepEqual(urls.slice(-2),[audio,dead]);
});

test('master wins over a track from another host but not over the main player', () => {
  const frames = [...live,{frameId:3,result:{url:'https://ads.example',videos:[],resources:[],iframes:[]}}];
  const master = 'https://hls3.example/master';
  const track = 'https://hls5.example/audio';
  const ad = 'https://ads.example/ad.m3u8';
  const urls = ranked(frames,[hls('',1000,{url:master}),hls('',60000,{url:track}),hls('',60000,{url:ad,frameId:3})],
    {[master]:'master',[track]:'audio',[ad]:'master'});
  assert.equal(urls[0],master);
});

test('the latest channel comes first and one left behind by navigation yields to it', () => {
  const [old,current,audio] = ['old','current','audio'].map(name => `https://hls.example/${name}`);
  const roles = {[old]:'master',[current]:'master',[audio]:'audio'};
  assert.equal(ranked(live,[hls('old',50000),hls('current',58000)],roles)[0],current);
  assert.equal(ranked(live,[hls('old',50000,{stale:true}),hls('current',58000)],{...roles,[current]:'stream'})[0],current);
  assert.equal(ranked(live,[hls('old',1000,{stale:true}),hls('audio',60000)],roles)[0],old);
  const file = 'https://cdn.example/next.mp4';
  assert.equal(ranked(live,[hls('old',1000,{stale:true}),{url:file,kind:'video',frameId:0,time:60000}],roles)[0],file);
});

test('main playing iframe outranks a smaller simultaneously playing advertisement', () => {
  const frames=[
    {frameId:7,result:{url:'https://player.example',videos:[{sources:['blob:https://player.example/main'],playing:true,visible:true,area:500000}],resources:[],iframes:[]}},
    {frameId:9,result:{url:'https://ads.example',videos:[{sources:['blob:https://ads.example/ad'],playing:true,visible:true,area:20000}],resources:[],iframes:[]}},
  ];
  const candidates=buildCandidates({url:'https://example.com'},frames,[
    {url:'https://content.example/stream.m3u8',kind:'hls',frameId:7,time:1000},
    {url:'https://ads.example/master.m3u8',kind:'hls',frameId:9,time:2000},
  ],2000);
  assert.equal(candidates[0].url,'https://content.example/stream.m3u8');
});
