export function scanFrame() {
  const videos = [];
  function walk(root) {
    for (const video of root.querySelectorAll('video')) {
      const bounds = video.getBoundingClientRect();
      const style = getComputedStyle(video);
      const width = Math.max(0,Math.min(bounds.right,innerWidth) - Math.max(bounds.left,0));
      const height = Math.max(0,Math.min(bounds.bottom,innerHeight) - Math.max(bounds.top,0));
      videos.push({
        sources:[video.currentSrc, video.src, ...[...video.querySelectorAll('source')].map(source => source.src)].filter(Boolean),
        playing:!video.paused && !video.ended && video.readyState >= 2,
        visible:width > 0 && height > 0 && style.visibility !== 'hidden' && style.display !== 'none',
        area:width * height, encrypted:Boolean(video.mediaKeys),
      });
    }
    for (const node of root.querySelectorAll('*')) if (node.shadowRoot) walk(node.shadowRoot);
  }
  walk(document);
  return {
    url:location.href,title:document.title,videos,
    resources:performance.getEntriesByType('resource').map(entry => entry.name),
    iframes:[...document.querySelectorAll('iframe')].map(frame => frame.src).filter(Boolean),
  };
}

export function scanPlayerConfig() {
  const urls = [];
  function collect(value, depth = 0) {
    if (!value || depth > 4 || urls.length >= 50) return;
    if (typeof value === 'string' && value.length <= 16384) urls.push(value);
    else if (Array.isArray(value)) for (const item of value.slice(0,30)) collect(item,depth + 1);
    else if (typeof value === 'object') {
      for (const key of ['file','src','url','sources','playlist','items']) collect(value[key],depth + 1);
    }
  }
  try { if (typeof window.jwplayer === 'function') collect(window.jwplayer().getPlaylist()); } catch {}
  try {
    const players = window.videojs?.getPlayers?.() || {};
    for (const player of Object.values(players).slice(0,10)) collect(player.currentSources?.());
  } catch {}
  return {url:location.href,config:urls};
}
