import {httpURL, mediaType, buildCandidates, playlistRole, trackRole, rankSources} from './media.mjs';
import {scanFrame, scanPlayerConfig} from './scan.mjs';

const requests = new Map();
const writes = new Map();
const epochs = new Map();
const navigations = new Set();
const headerNames = new Map([['referer','Referer'],['origin','Origin'],['user-agent','User-Agent']]);
const filter = {urls:['http://*/*','https://*/*'],types:['media','xmlhttprequest','other','sub_frame']};

function writeSession(key, action) {
  const pending = (writes.get(key) || Promise.resolve()).catch(() => {}).then(action);
  writes.set(key,pending);
  pending.finally(() => { if (writes.get(key) === pending) writes.delete(key); }).catch(() => {});
}

function clearTab(tabId) {
  epochs.set(tabId,(epochs.get(tabId) || 0) + 1);
  const key = `media:${tabId}`;
  writeSession(key,() => chrome.storage.session.remove(key));
}

/** Single-page sites change the address around the only request for the master playlist, so nothing is dropped. */
function markStale(tabId, now) {
  const key = `media:${tabId}`;
  writeSession(key,async () => {
    const stored = (await chrome.storage.session.get(key))[key] || [];
    await chrome.storage.session.set({[key]:stored.map(entry => now - entry.time > 10000 ? {...entry,stale:true} : entry)});
  });
}

chrome.webRequest.onHeadersReceived.addListener(details => { navigations.add(details.tabId); },
  {urls:filter.urls,types:['main_frame']});
chrome.webRequest.onBeforeSendHeaders.addListener(details => {
  if (details.tabId < 0) return;
  const headers = {};
  for (const header of details.requestHeaders || []) {
    const name = headerNames.get(header.name.toLowerCase());
    if (name && header.value) headers[name] = header.value;
  }
  requests.set(details.requestId,{headers,epoch:epochs.get(details.tabId) || 0});
  if (requests.size > 500) requests.delete(requests.keys().next().value);
},filter,['requestHeaders','extraHeaders']);

chrome.webRequest.onHeadersReceived.addListener(details => {
  if (details.tabId < 0 || details.statusCode < 200 || details.statusCode >= 300) return;
  const mime = details.responseHeaders?.find(header => header.name.toLowerCase() === 'content-type')?.value || '';
  const kind = mediaType(details.url,mime);
  if (!kind) return;
  const request = requests.get(details.requestId);
  if (request && request.epoch !== (epochs.get(details.tabId) || 0)) return;
  const record = {url:details.url,kind,mime,frameId:details.frameId,time:details.timeStamp,
    documentId:details.documentId,headers:request?.headers || {},initiator:details.initiator};
  const key = `media:${details.tabId}`;
  writeSession(key,async () => {
    const stored = (await chrome.storage.session.get(key))[key] || [];
    const entries = stored.filter(entry => entry.url !== record.url).concat(record).slice(-40);
    await chrome.storage.session.set({[key]:entries});
  });
},filter,['responseHeaders']);

for (const event of [chrome.webRequest.onCompleted,chrome.webRequest.onErrorOccurred]) {
  event.addListener(details => requests.delete(details.requestId),filter);
}
chrome.tabs.onRemoved.addListener(clearTab);
chrome.tabs.onUpdated.addListener((tabId,change) => {
  if (!change.url && change.status !== 'loading') return;
  if (navigations.delete(tabId)) clearTab(tabId);
  else if (change.url) markStale(tabId,Date.now());
});

async function inspect(url) {
  let role = null;
  try {
    const response = await fetch(url,{signal:AbortSignal.timeout(3000)});
    const text = await response.text();
    role = playlistRole(text);
    const init = role === 'stream' && text.match(/#EXT-X-MAP:.*?URI="([^"]+)"/)?.[1];
    if (!init) return role;
    const segment = await fetch(new URL(init,response.url),{headers:{Range:'bytes=0-65535'},signal:AbortSignal.timeout(3000)});
    return segment.ok ? trackRole(new TextDecoder('latin1').decode(await segment.arrayBuffer())) : role;
  } catch { return role; }
}

async function scan(tabId) {
  const tab = await chrome.tabs.get(tabId);
  if (!httpURL(tab.url)) throw new Error('Відкрийте звичайну вебсторінку з відео.');
  let frames = [];
  let configs = [];
  try {
    frames = (await chrome.scripting.executeScript({target:{tabId,allFrames:true},func:scanFrame})).filter(frame => frame.result?.url);
    configs = await chrome.scripting.executeScript({target:{tabId,allFrames:true},world:'MAIN',func:scanPlayerConfig});
  } catch (error) {
    if (!frames.length) throw new Error('Chrome не дозволив перевірити цю вкладку. Перевірте доступ розширення до сайту.');
  }
  for (const frame of frames) {
    frame.result.config = configs.find(config => config.frameId === frame.frameId)?.result?.config || [];
  }
  const key = `media:${tabId}`;
  await writes.get(key);
  const network = (await chrome.storage.session.get(key))[key] || [];
  const found = buildCandidates(tab,frames,network);
  const roles = new Map();
  await Promise.all(found.filter(source => source.type === 'hls' && !source.blocked).map(async source => {
    roles.set(source.url,await inspect(source.url));
  }));
  const candidates = rankSources(found,roles);
  for (const candidate of candidates) candidate.headers['User-Agent'] ||= navigator.userAgent;
  const encrypted = frames.some(frame => frame.result.videos?.some(video => video.playing && video.encrypted));
  return {tab:{id:tab.id,url:tab.url,title:tab.title},candidates,encrypted};
}

function serverURL(value) {
  const url = httpURL(value);
  if (!url || new URL(url).search) throw new Error('Вкажіть адресу TVCast, наприклад http://localhost:7730');
  return url.replace(/\/+$/,'');
}

async function api(path, body) {
  const stored = await chrome.storage.local.get('server');
  const server = serverURL(stored.server || 'http://localhost:7730');
  let response;
  try {
    response = await fetch(server + path,{
      method:body === undefined ? 'GET' : 'POST',cache:'no-store',signal:AbortSignal.timeout(25000),
      ...(body === undefined ? {} : {headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),
    });
  } catch { throw new Error('Сервер TVCast недоступний. Перевірте адресу та чи запущений сервер.'); }
  let result;
  try { result = await response.json(); }
  catch { throw new Error('За цією адресою не знайдено API TVCast.'); }
  if (!response.ok) throw new Error(result.error || `Помилка сервера: ${response.status}`);
  return result;
}

async function dispatch(message) {
  if (message.type === 'scan') return scan(message.tabId);
  if (message.type === 'status') return api('/api/status');
  if (message.type === 'settings') {
    const server = serverURL(message.server);
    await chrome.storage.local.set({server});
    return {server};
  }
  if (message.type === 'send') {
    const source = message.source;
    if (!source || source.blocked || !httpURL(source.url)) throw new Error('Це джерело не можна передати серверу.');
    const status = await api('/api/status');
    if (!status.connected) await api('/api/connect',{});
    await api(message.queue ? '/api/queue' : '/api/cast',{
      url:source.url,kind:source.kind,headers:source.headers || {},
      page_url:source.page_url,title:source.title,
    });
    return {url:source.url};
  }
  throw new Error('Невідома команда розширення.');
}

chrome.runtime.onMessage.addListener((message,sender,respond) => {
  if (sender.id !== chrome.runtime.id || !sender.url?.startsWith(chrome.runtime.getURL(''))) return false;
  dispatch(message).then(data => respond({ok:true,data}),error => respond({ok:false,error:error.message}));
  return true;
});
