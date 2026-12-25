import {unwatchable} from './media.mjs';

const $ = id => document.getElementById(id);
let tabId;
let candidates = [];
let selected = null;
let manual = false;
let busy = false;
let encrypted = false;
let pendingURL = null;

async function message(type, values = {}) {
  const response = await chrome.runtime.sendMessage({type,...values});
  if (!response?.ok) throw new Error(response?.error || 'Розширення не відповіло. Відкрийте його ще раз.');
  return response.data;
}
function notice(text, good = false) {
  $('message').textContent = text;
  $('message').dataset.tone = good ? 'good' : '';
  $('message').hidden = !text;
}
function controls() {
  const source = candidates.find(source => source.url === selected);
  $('send').disabled = busy || !source || source.blocked || (encrypted && !manual) || (!manual && (source?.type === 'page' || unwatchable(source)));
  $('enqueue').disabled = $('send').disabled;
  $('scan').disabled = busy;
  $('send').firstChild.textContent = busy ? 'Зачекайте… ' : manual ? 'Відправити вибране ' : 'Відправити на сервер ';
}
function renderSources() {
  $('count').textContent = candidates.length;
  $('sources').replaceChildren();
  for (const [index,source] of candidates.entries()) {
    const row = document.createElement('label');
    row.className = `source${source.playing ? ' playing' : ''}${source.blocked ? ' blocked' : ''}`;
    const radio = document.createElement('input');
    radio.type = 'radio';radio.name = 'source';radio.value = source.url;
    radio.checked = selected === source.url;radio.disabled = source.blocked;
    radio.addEventListener('click',() => { selected = source.url;manual = true;controls(); });
    const body = document.createElement('div');body.className = 'source-body';
    const title = document.createElement('div');title.className = 'source-title';
    const label = document.createElement('span');
    label.textContent = source.provider || ({master:'Загальний плейлист',video:'Лише відео, без звуку',audio:'Лише звук',dead:'Неактивна трансляція'}[source.role]) || ({hls:'HLS-трансляція',dash:'DASH-трансляція',video:'Відеофайл',page:'Сторінка плеєра'}[source.type]) || `Відео ${index + 1}`;
    const tag = document.createElement('span');tag.className = 'tag';
    tag.textContent = source.blocked ? 'DRM' : source.playing ? 'Активне' : source.type === 'page' ? 'Резерв' : 'Джерело';
    title.append(label,tag);
    const address = document.createElement('div');address.className = 'source-url';
    const url = new URL(source.url);address.textContent = url.host + url.pathname;address.title = address.textContent;
    body.append(title,address);row.append(radio,body);$('sources').append(row);
  }
  if (!candidates.length) {
    const empty = document.createElement('p');empty.className = 'empty';
    empty.textContent = 'Запустіть відео на сторінці та натисніть «Сканувати».';$('sources').append(empty);
  }
  controls();
}
async function scan() {
  const result = await message('scan',{tabId});
  candidates = result.candidates;encrypted = result.encrypted;
  $('page-title').textContent = result.tab.title || 'Відео з вкладки';
  if (!manual || !candidates.some(source => source.url === selected)) {
    selected = candidates.find(source => !source.blocked)?.url || null;manual = false;
  }
  const direct = candidates.some(source => source.type !== 'page' && !source.blocked && !unwatchable(source));
  $('hint').textContent = encrypted ? 'Активний плеєр використовує DRM. Його не можна передати як звичайний відеопотік.'
    : candidates.length && !direct ? 'Повного відео поки не знайдено. Оновіть сторінку, запустіть відео й повторіть пошук або виберіть джерело вручну.'
    : candidates.length ? 'Активне джерело вибране автоматично. За потреби оберіть інше нижче.'
      : 'Якщо відео вже грає, перезапустіть його: так розширення побачить запит до потоку.';
  renderSources();
}
async function refreshStatus() {
  try {
    const status = await message('status');
    $('status').textContent = status.connected ? 'Канал підключений' : 'Сервер на зв’язку';$('status').dataset.tone = 'good';
    if (pendingURL && status.url === pendingURL) {
      if (status.mode === 'media') { notice('Відео вже у вашому ефірі.',true);pendingURL = null; }
      else notice('Джерело надіслано. Поки воно готується, на телевізорі залишається заставка.',true);
    }
    if (status.error && pendingURL) { notice(status.error);pendingURL = null; }
  } catch (error) { $('status').textContent = 'Немає з’єднання';$('status').dataset.tone = 'bad'; }
}
async function run(action) {
  if (busy) return;
  busy = true;controls();notice('');
  try { await action(); }
  catch (error) { notice(error.message); }
  finally { busy = false;controls(); }
}
$('scan').addEventListener('click',() => run(scan));
const submit = queue => run(async () => {
  const chosen = manual ? selected : null;
  await scan();
  if (chosen) selected = chosen;
  const source = candidates.find(source => source.url === selected);
  if (!source || source.blocked || (!manual && (encrypted || unwatchable(source)))) throw new Error('Не знайдено доступне джерело. Запустіть відео й повторіть сканування.');
  await message('send',{source,queue});pendingURL = queue ? null : source.url;
  await refreshStatus();
  if (queue) notice('Додано в чергу TVCast.',true);
});
$('send').addEventListener('click',() => submit(false));
$('enqueue').addEventListener('click',() => submit(true));
$('server-form').addEventListener('submit',event => {
  event.preventDefault();run(async () => {
    const result = await message('settings',{server:$('server').value.trim()});$('server').value = result.server;
    await refreshStatus();notice('Адресу сервера збережено.',true);
  });
});
$('open-panel').addEventListener('click',async () => {
  const stored = await chrome.storage.local.get('server');
  chrome.tabs.create({url:stored.server || 'http://localhost:7730'});
});
async function init() {
  const stored = await chrome.storage.local.get('server');$('server').value = stored.server || 'http://localhost:7730';
  const tabs = await chrome.tabs.query({active:true,currentWindow:true});
  tabId = tabs[0]?.id;
  await Promise.all([run(scan),refreshStatus()]);
}
init().catch(error => notice(error.message));
setInterval(refreshStatus,2000);
