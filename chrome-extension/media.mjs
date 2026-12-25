export function httpURL(value, base) {
  if (typeof value !== 'string' || !value.trim()) return null;
  try {
    const url = new URL(value, base);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null;
    url.hash = '';
    return url.href;
  } catch { return null; }
}

export function mediaType(value, mime = '') {
  const address = httpURL(value);
  if (!address) return null;
  const path = new URL(address).pathname.toLowerCase();
  mime = mime.toLowerCase().split(';')[0].trim();
  if (/\.m3u8$/.test(path) || /mpegurl/.test(mime)) return 'hls';
  if (/\.mpd$/.test(path) || mime === 'application/dash+xml') return 'dash';
  if (mime.startsWith('audio/')) return null;
  if (/\.(?:ts|m4s|cmfv|cmfa|aac|vtt)$/.test(path) || /(?:mp2t|iso\.segment)/.test(mime)) return null;
  if (/(?:^|\/)(?:init|seg(?:ment)?|chunk|frag(?:ment)?)[-_]?\d+(?:[.\/_-]|$)/.test(path)) return null;
  if (/\.(?:mp4|webm|mov|mkv|m4v|avi|ogv)$/.test(path) || mime.startsWith('video/')) return 'video';
  return null;
}

export function providerURL(value) {
  const address = httpURL(value);
  if (!address) return null;
  const url = new URL(address);
  const host = url.hostname.toLowerCase();
  const parts = url.pathname.split('/').filter(Boolean);
  let id;
  if (host === 'youtu.be') id = parts[0];
  else if (['youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtube-nocookie.com', 'www.youtube-nocookie.com'].includes(host)) {
    id = url.searchParams.get('v') || (['embed', 'shorts', 'live'].includes(parts[0]) ? parts[1] : null);
  }
  if (id && /^[\w-]{11}$/.test(id)) return {url:`https://www.youtube.com/watch?v=${id}`,provider:'YouTube'};
  if (host === 'player.twitch.tv') {
    const channel = url.searchParams.get('channel');
    const video = url.searchParams.get('video')?.replace(/^v/, '');
    if (channel && /^\w{1,25}$/.test(channel)) return {url:`https://www.twitch.tv/${channel}`,provider:'Twitch'};
    if (video && /^\d+$/.test(video)) return {url:`https://www.twitch.tv/videos/${video}`,provider:'Twitch'};
  }
  if (['twitch.tv', 'www.twitch.tv', 'm.twitch.tv'].includes(host)) {
    if (parts[0] === 'videos' && /^\d+$/.test(parts[1])) return {url:`https://www.twitch.tv/videos/${parts[1]}`,provider:'Twitch'};
    if (parts.length === 1 && /^\w{1,25}$/.test(parts[0]) && !['directory','downloads','settings','subscriptions'].includes(parts[0])) {
      return {url:`https://www.twitch.tv/${parts[0]}`,provider:'Twitch'};
    }
    if (parts[1] === 'clip' && parts[2]) return {url:address,provider:'Twitch'};
  }
  if (host === 'clips.twitch.tv' && parts.length === 1) return {url:address,provider:'Twitch'};
  return null;
}

export function buildCandidates(tab, frames = [], network = [], now = Date.now()) {
  const found = new Map();
  const active = new Set();
  const encrypted = new Set();
  const prominence = new Map();
  const frameURLs = new Map();
  for (const frame of frames) {
    const result = frame.result || {};
    frameURLs.set(frame.frameId, result.url);
    if (result.videos?.some(video => video.playing && video.visible)) active.add(frame.frameId);
    prominence.set(frame.frameId, Math.min(120,Math.max(0,...(result.videos || []).filter(video => video.visible).map(video => (video.area || 0)/3000))));
    if (result.videos?.some(video => video.encrypted)) encrypted.add(frame.frameId);
  }
  function add(record) {
    const url = httpURL(record.url);
    if (!url) return;
    record = {title:tab.title || 'Відео', ...record, url};
    const frameURL = httpURL(frameURLs.get(record.frameId)) || httpURL(tab.url);
    record.page_url ||= frameURL;
    record.headers = {...(httpURL(frameURL) ? {Referer:frameURL} : {}), ...record.headers};
    record.blocked = encrypted.has(record.frameId);
    const previous = found.get(url);
    if (previous) {
      const preferred = record.score > previous.score ? record : previous;
      found.set(url, {...preferred, headers:{...previous.headers, ...record.headers}, blocked:previous.blocked || record.blocked});
    } else found.set(url, record);
  }
  const topProvider = providerURL(tab.url);
  if (topProvider) add({...topProvider,kind:'page',type:topProvider.provider,score:800,frameId:0,playing:true});
  for (const frame of frames) {
    const data = frame.result || {};
    const frameId = frame.frameId;
    const playing = active.has(frameId);
    const provider = providerURL(data.url);
    if (provider) add({...provider,kind:'page',type:provider.provider,score:playing ? 390 + prominence.get(frameId) : 300,frameId,playing});
    for (const video of data.videos || []) {
      for (const value of video.sources || []) {
        const url = httpURL(value, data.url);
        if (!url) continue;
        const type = mediaType(url) || 'video';
        add({url,kind:'media',type,frameId,playing:video.playing,
          score:160 + (video.playing ? 200 : 0) + (video.visible ? 35 : 0) + Math.min(120,(video.area || 0)/3000)});
      }
    }
    for (const value of [...(data.resources || []), ...(data.config || [])]) {
      const url = httpURL(value, data.url);
      const type = mediaType(url);
      if (type) add({url,kind:'media',type,frameId,playing,score:130 + (playing ? 180 : 0) + (['hls','dash'].includes(type) ? 40 : 0)});
    }
    for (const value of data.iframes || []) {
      const url = httpURL(value, data.url);
      if (!url) continue;
      const embedded = providerURL(url);
      if (embedded) add({...embedded,kind:'page',type:embedded.provider,frameId,score:300});
      else if (/(?:player|embed|video|stream|kodik|aniboom|collaps)/i.test(url)) {
        add({url,kind:'page',type:'page',frameId,score:35});
      }
    }
    if (data.videos?.length && !provider) add({url:data.url,kind:'page',type:'page',frameId,score:15});
  }
  for (const record of network) {
    const document = frames.find(frame => frame.frameId === record.frameId);
    if (record.documentId && document?.documentId && record.documentId !== document.documentId) continue;
    const type = record.kind || mediaType(record.url,record.mime);
    if (!type) continue;
    const frameId = frameURLs.has(record.frameId) ? record.frameId : [...frameURLs].find(([,url]) => {
      try { return new URL(url).origin === record.initiator; } catch { return false; }
    })?.[0] ?? record.frameId;
    const playing = active.has(frameId);
    add({...record,frameId,kind:'media',type,playing,
      score:(type === 'hls' ? 190 : type === 'dash' ? 180 : 125) + (playing ? 190 : 0)
        + (prominence.get(frameId) || 0) + Math.max(0,20 - (now - (record.time || 0))/1000)
        + (/master/i.test(new URL(record.url).pathname) ? 10 : 0)});
  }
  return [...found.values()].sort(byRank);
}

function byRank(a, b) {
  return Number(a.blocked) - Number(b.blocked) || b.score - a.score;
}

/** Players re-request track playlists constantly, so an audio-only track would outrank its older master on freshness. */
export function preferMasters(candidates, masters) {
  const host = source => new URL(source.url).host;
  return candidates.map(source => {
    if (!masters.has(source.url)) return source;
    const tracks = candidates.filter(other => other.type === 'hls' && !masters.has(other.url)
      && other.frameId === source.frameId && host(other) === host(source));
    return {...source,score:Math.max(source.score,...tracks.map(track => track.score + 1 + source.score/1000))};
  }).sort(byRank);
}
