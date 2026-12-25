/* panel.js: the side panel. It starts the AI Suite helper (native messaging) while it is open, shows the
 * conversation, asks before acting, and passes the model's tool calls to browser.js.
 *
 *   panel -> helper: hello, run, result, stop, new, set, prepare, suggest
 *   helper -> panel: state, status, stream, tool, done, suggestions, fatal
 */
import { Browser, Stopped } from './browser.js';
import { RISK_WORDS, offLimits, siteOf } from './rules.js';

const HOST = 'com.aisuite.browser';
const $ = (id) => document.getElementById(id);
const make = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
const token = () => Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, '0')).join('');

const S = {
  port: null, state: null, error: '', run: null, picks: [], settings: { mode: 'ask', realInput: true, ideas: true, sites: {}, theme: null },
  tab: null, pinned: Number(new URLSearchParams(location.search).get('tab')) || 0, bubble: null, picking: 0, nextPick: 1, suggest: 0,
};

const browser = new Browser({
  settings: () => S.settings,
  asked: () => S.run?.text || '',
  note: (t) => line(t, 'small'),
  ask: askPerson,
  progress: (t) => { if (S.run) { S.run.status = t; tick(); } },
  cancelled: () => { if (S.run) stopRun('You closed the browser’s debugging bar, so I stopped.'); },
});

// ------------------------------------------------------------------ settings kept in the browser
async function loadSettings() {
  const got = await chrome.storage.local.get(['mode', 'realInput', 'ideas', 'sites', 'theme']);
  Object.assign(S.settings, got);
  S.settings.sites = got.sites || {};
  applyTheme(S.settings.theme);
  $('mode').value = S.settings.mode;
  $('realIn').checked = S.settings.realInput;
  $('ideas').checked = S.settings.ideas;
}
const keep = (o) => { Object.assign(S.settings, o); return chrome.storage.local.set(o); };
function applyTheme(t) { if (t) for (const [k, v] of Object.entries(t)) document.documentElement.style.setProperty('--' + k, v); }

// ------------------------------------------------------------------ the helper
function connect() {
  S.error = '';
  let port;
  try { port = chrome.runtime.connectNative(HOST); } catch (e) { return lost(String(e.message || e)); }
  S.port = port;
  port.onMessage.addListener(onHost);
  port.onDisconnect.addListener(() => { if (S.port === port) lost(chrome.runtime.lastError?.message || 'The AI Suite helper stopped.'); });
  send({ type: 'hello', version: chrome.runtime.getManifest().version });
  $('setup').hidden = true;
  if (!$('log').querySelector('.turn')) $('empty').hidden = false;
}
function lost(why) {
  S.port = null; S.state = null;
  const missing = /not found|forbidden|not registered/i.test(why);
  S.error = why;
  if (S.run) finish({ error: 'The AI Suite helper stopped, so this task ended.' });
  $('dot').className = 'dot bad';
  $('modelName').textContent = 'Not connected';
  $('modelWhere').textContent = '';
  $('setupWhy').textContent = missing ? 'The extension is in. The last step is letting it talk to your AI Suite:' : `It was connected, but the helper stopped (${why.replace(/\.$/, '')}).`;
  $('setup').querySelector('ol').hidden = !missing;
  $('setup').hidden = false; $('empty').hidden = true;
  update();
}
function send(m) { try { S.port?.postMessage(m); } catch { /* onDisconnect says it */ } }

function onHost(m) {
  switch (m.type) {
    case 'state': S.state = { ...S.state, ...m }; if (m.theme) { keep({ theme: m.theme }); applyTheme(m.theme); } drawState(); break;
    case 'status': status(m.text); break;
    case 'stream': if (S.run && m.run === S.run.id) stream(m.kind, m.text); break;
    case 'tool': if (S.run && m.run === S.run.id) tool(m); else send({ type: 'result', id: m.id, ok: false, text: 'stopped', stopped: true }); break;
    case 'done': if (S.run && m.run === S.run.id) finish(m); break;
    case 'suggestions': if (S.bubble && S.bubble.ask === m.id && m.items?.length) moreIdeas(m.items); break;
    case 'fatal': S.error = m.text; status(''); $('modelName').textContent = 'Something went wrong'; $('modelWhere').textContent = m.text; $('dot').className = 'dot bad'; break;
    default:
  }
}

// ------------------------------------------------------------------ the top line and its menus
// The same mark as in Chat-Bot: 💀 = unfiltered (abliterated / uncensored).
function named(el, m) {
  el.textContent = m.name;
  if (!m.uncensored) return el;
  const s = make('span', 'skull', '💀'); s.title = 'Unfiltered: no refusal filter'; s.setAttribute('role', 'img'); s.setAttribute('aria-label', 'Unfiltered');
  el.prepend(s, ' ');
  return el;
}
function drawState() {
  const s = S.state;
  if (!s) return;
  const u = s.using;
  $('dot').className = 'dot ' + (s.error ? 'bad' : u?.loaded ? 'ok' : '');
  named($('modelName'), u || { name: s.error ? 'No model' : 'Looking for your models…' });
  $('modelWhere').textContent = s.error || (u ? `${s.host_label} · ${u.loaded ? 'loaded' : 'loads when you ask'}${u.tools ? '' : ' · can read, can’t act'}` : '');
  $('cant').hidden = !u || u.tools;
  if (u && !u.tools) $('cant').firstElementChild.textContent = `${u.name} can read pages and answer, but it can’t click or type.`;
  const h = $('hostSel');
  h.replaceChildren(new Option(`Same as AI Suite${s.suite_label ? ` (${s.suite_label})` : ''}`, ''), ...(s.hosts || []).map((x) => new Option(x.label, x.id)));
  h.value = s.own_host || '';
  const e = $('effSel');
  e.replaceChildren(...[['low', 'Low (fastest)'], ['medium', 'Medium'], ['high', 'High'], ['xhigh', 'Extra high'], ['max', 'Max']].map(([v, t]) => new Option(t, v)));
  e.value = s.effort || 'low';
  const box = $('models');
  box.replaceChildren();
  const row = (tag, m, info, on, title) => {
    const b = make('button'); b.type = 'button'; b.setAttribute('role', 'radio'); b.setAttribute('aria-checked', on ? 'true' : 'false');
    if (title) b.title = title;
    b.append(named(make('span', 'n'), m), make('span', 't', info));
    b.addEventListener('click', () => { send({ type: 'set', model: tag }); closePops(); });
    box.append(b);
  };
  row(null, { name: 'Whatever I have loaded' }, s.pinned ? '' : u ? '✓' : '', !s.pinned, 'Uses the model that is loaded on this host, or the one last used in Chat-Bot');
  box.append(make('hr'));
  for (const m of s.models || []) row(m.tag, m, [m.loaded ? 'loaded' : '', m.good ? 'good at this' : '', m.vision ? 'sees' : '', m.tools ? '' : 'reads only', m.gb ? `${Math.round(m.gb)} GB` : ''].filter(Boolean).join(' · '), s.pinned === m.tag, m.blurb || '');
  $('about').textContent = `Version ${chrome.runtime.getManifest().version}. Pages are read by your own model on ${s.host_label || 'your host'}. Nothing goes to a cloud service.`;
  const mine = chrome.runtime.getManifest().version;
  if (s.ext_version && s.ext_version !== mine && !S.run) {
    const b = make('button', '', 'Reload it'); b.type = 'button';
    b.addEventListener('click', () => chrome.runtime.reload());
    $('about').append(' ', `Version ${s.ext_version} of this extension is ready. `, b);
    $('modelWhere').textContent += ' · extension update in settings';
  }
  update();
}
function status(text) {
  if (S.run) { S.run.status = text; tick(); } else if (S.state && text) $('modelWhere').textContent = text; else drawState();
}
function openPop(btn, pop) {
  const was = !pop.hidden;
  closePops();
  if (was) return;
  pop.hidden = false; btn.setAttribute('aria-expanded', 'true');
  if (pop === $('setPop')) drawSites();
}
function closePops() { for (const [b, p] of [['modelBtn', 'modelPop'], ['setBtn', 'setPop']]) { $(p).hidden = true; $(b).setAttribute('aria-expanded', 'false'); } }
function drawSites() {
  const site = S.tab ? siteOf(S.tab.url) : '';
  $('siteRow').hidden = !site;
  $('siteName').textContent = site;
  $('siteSel').value = S.settings.sites[site] || '';
  $('siteList').replaceChildren(...Object.entries(S.settings.sites).filter(([k]) => k !== site).map(([k, v]) => {
    const d = make('div'), b = make('button', '', 'Forget');
    b.type = 'button';
    b.addEventListener('click', () => { const sites = { ...S.settings.sites }; delete sites[k]; keep({ sites }); drawSites(); });
    d.append(make('span', '', `${k}: ${v === 'always' ? 'always allowed' : 'never used'}`), b);
    return d;
  }));
}

// ------------------------------------------------------------------ which tab
async function lookAtTab() {
  let t = null;
  try { t = S.pinned ? await chrome.tabs.get(S.pinned) : (await chrome.tabs.query({ active: true, currentWindow: true }))[0]; } catch { /* closed */ }
  if (S.tab && t && S.tab.id !== t.id && S.picks.length && !S.run) dropPicks();        // what was pointed at belongs to its tab
  S.tab = t || null;
  update();
}
function update() {
  const running = !!S.run;
  const t = S.tab, off = t ? offLimits(t.url || '') : 'no page';
  $('whereText').textContent = running ? `Working in: ${S.run.title || 'this tab'}` : !t ? '' : off ? `This is ${off}: open a website, or ask me to` : (t.title || siteOf(t.url));
  const f = $('fav');
  f.hidden = running || !t?.favIconUrl || !!off || !/^(https?|data):/.test(t.favIconUrl);
  if (!f.hidden && f.src !== t.favIconUrl) f.src = t.favIconUrl;
  $('send').classList.toggle('stop', running);
  $('send').setAttribute('aria-label', running ? 'Stop' : 'Send');
  $('send').disabled = !S.port || (!running && !$('say').value.trim());
  $('pickBtn').disabled = running || !!off || !S.port;
  $('pickBtn').classList.toggle('on', !!S.picking);
}

// ------------------------------------------------------------------ the conversation
const atEnd = () => { const l = $('log'); return l.scrollHeight - l.scrollTop - l.clientHeight < 60; };
function add(node, to = $('log')) { const stick = atEnd(); to.append(node); if (stick) $('log').scrollTop = $('log').scrollHeight; return node; }
const stay = (fn) => { const stick = atEnd(); fn(); if (stick) $('log').scrollTop = $('log').scrollHeight; };

function line(text, cls = 'small', sub = '') {
  if (!S.run) return null;
  const s = make('div', 'step ' + cls);
  const t = make('span', '', text);
  if (sub) t.append(make('small', '', sub));
  s.append(make('i'), t);
  return add(s, S.run.box);
}
/* The one moving line at the end: what it's doing right now. */
function tick() {
  const r = S.run;
  if (!r) return;
  if (r.tickEl) { r.tickEl.remove(); r.tickEl = null; }
  if (r.waiting || !r.status) return;
  r.tickEl = line(r.status, 'run');
}

async function start(text, { fresh = false } = {}) {
  text = text.trim();
  if (!text || S.run || !S.port) return;
  await lookAtTab();
  if (!S.tab) return;
  closePops(); closeBubble();
  if (S.picking) stopPicking();
  const picks = S.picks;
  $('empty').hidden = true;
  const me = make('div', 'me');
  if (picks.length) me.append(make('span', 'on', picks.map((p) => `${p.n}. ${p.word} ${p.label}`).join('   ')));
  me.append(text);
  add(me);
  const box = add(make('div', 'turn'));
  S.run = { id: token(), text, box, title: S.tab.title || siteOf(S.tab.url), status: 'Reading the page', steps: 0, t0: Date.now(), say: null, think: null };
  $('say').value = ''; grow();
  $('log').scrollTop = $('log').scrollHeight;
  update(); tick();
  await browser.begin(S.tab.id);
  await Promise.all(picks.map((p) => p.shot));
  send({ type: 'run', id: S.run.id, text, fresh, picks: picks.map((p) => ({ n: p.n, kind: p.kind, line: p.line, text: p.text, image: p.image || '' })) });
  dropPicks();
}

function stream(kind, text) {
  const r = S.run;
  if (kind === 'think') {
    if (!r.think) {
      const d = make('details', 'think'), sum = make('summary', '', 'Thinking'), div = make('div');
      d.append(sum, div);
      if (r.tickEl) { r.tickEl.remove(); r.tickEl = null; }
      r.think = { d, sum, div, t0: Date.now() };
      add(d, r.box);
    }
    stay(() => { r.think.div.append(text); });
    return;
  }
  if (kind === 'text') {
    endThink();
    if (!r.say) { if (r.tickEl) { r.tickEl.remove(); r.tickEl = null; } r.say = { el: make('div', 'say'), raw: '' }; add(r.say.el, r.box); }
    r.say.raw += text;
    if (!r.say.due) r.say.due = requestAnimationFrame(() => { if (r.say) { r.say.due = 0; stay(() => markdown(r.say.raw, r.say.el)); } });
    return;
  }
  if (kind === 'drop') {                       // it was going round in circles: that wasn't an answer
    endThink();
    if (r.say) { if (r.say.due) cancelAnimationFrame(r.say.due); r.say.el.remove(); r.say = null; }
  }
  if (kind === 'end') { endThink(); endSay(false); }
}
function endThink() {
  const k = S.run?.think;
  if (!k) return;
  k.sum.textContent = `Thought for ${Math.max(1, Math.round((Date.now() - k.t0) / 1000))} s`;
  S.run.think = null;
}
function endSay(aside) {
  const r = S.run, s = r?.say;
  if (!s) return;
  if (s.due) cancelAnimationFrame(s.due);
  const raw = s.raw.trim();
  if (!raw) s.el.remove(); else { markdown(raw, s.el); r.lastSay = s.el; r.lastRaw = raw; }
  if (aside) s.el.classList.add('aside');
  r.say = null;
}

async function tool(m) {
  const r = S.run;
  endThink(); endSay(false);
  if (m.name !== '_view' && r.lastSay) { r.lastSay.classList.add('aside'); r.lastSay = null; }     // it was thinking out loud, not answering
  let out;
  try {
    if (m.name === '_view') { r.status = 'Reading the page'; tick(); out = { ok: true, text: '' }; }
    else { r.status = doing(m.name, m.args); tick(); out = await browser.act(m.name, m.args); r.steps++; }
    if (S.run !== r) return;
    if (r.tickEl) { r.tickEl.remove(); r.tickEl = null; }
    if (m.name !== '_view') line(out.did || doing(m.name, m.args), out.ok ? (out.small ? 'small' : 'ok') : out.said === 'no' ? 'no' : 'bad', out.ok ? out.more || '' : out.said === 'no' ? 'You said no' : out.text);
    r.status = 'Reading the page'; tick();
    const view = m.view ? await browser.view(m.view) : null;
    if (S.run !== r) return;
    r.status = 'Thinking what to do next'; tick();
    if (view?.title) { r.title = view.title; update(); }
    send({ type: 'result', id: m.id, ok: out.ok, text: out.text, keep: !!out.keep, image: out.image || '', view });
  } catch (e) {
    if (e instanceof Stopped || S.run !== r) return;
    if (r.tickEl) { r.tickEl.remove(); r.tickEl = null; }
    const text = /Cannot access|cannot be scripted|extensions gallery/i.test(e.message) ? "The browser doesn't let extensions use this page." : `The page couldn't be read (${e.message}).`;
    line(text, 'bad');
    r.status = 'Thinking what to do next'; tick();
    send({ type: 'result', id: m.id, ok: false, text, view: { text, url: '', title: '' } });
  }
}
function doing(name, a = {}) {
  const t = { click: 'Clicking', type_text: 'Typing', choose_option: 'Choosing an option', press_key: `Pressing ${a.key || 'a key'}`, scroll: `Scrolling ${a.direction || 'down'}`, find: `Looking for “${String(a.text || '').slice(0, 50)}”`,
    read_page: 'Reading the page', go_to: `Opening ${String(a.address || '').slice(0, 60)}`, open_tab: `Opening ${String(a.address || '').slice(0, 60)} in a new tab`, go_back: 'Going back', switch_tab: 'Switching tabs', wait: 'Waiting',
    list_controls: `Listing the ${/field/.test(a.kind) ? 'fields' : 'checkboxes'}`, tick_many: `${a.on === false ? 'Unticking' : 'Ticking'} ${a.targets?.length || 'some'} boxes`, fill_many: `Filling in ${a.fields?.length || 'some'} fields`, look: 'Looking at the page' };
  return t[name] || name;
}

function finish(m) {
  const r = S.run;
  if (!r) return;
  endThink(); endSay(false);
  if (r.tickEl) { r.tickEl.remove(); r.tickEl = null; }
  if (r.gate) r.gate.close();
  if (m.text && m.text !== r.lastRaw) {                  // the final wording: over what was streamed, when that was the answer
    const s = r.lastSay || add(make('div', 'say'), r.box);
    markdown(m.text, s); r.lastRaw = m.text;
  }
  if (m.error) line(m.error, 'bad');
  if (m.note) line(m.note, 'small');
  const secs = Math.round((Date.now() - r.t0) / 1000);
  const foot = make('div', 'foot');
  foot.append(make('span', '', [r.steps ? `${r.steps} step${r.steps > 1 ? 's' : ''}` : '', secs >= 60 ? `${Math.floor(secs / 60)} min ${secs % 60} s` : `${secs} s`, m.model ? (m.uncensored ? '💀 ' : '') + m.model : ''].filter(Boolean).join(' · ')));
  if (r.lastRaw && !m.error) {
    const c = make('button', '', 'Copy'), raw = r.lastRaw; c.type = 'button';
    c.addEventListener('click', () => navigator.clipboard.writeText(raw).then(() => { c.textContent = 'Copied'; setTimeout(() => { c.textContent = 'Copy'; }, 1400); }));
    foot.append(c);
  }
  if (m.more) { const b = make('button', '', 'Keep going'); b.type = 'button'; b.addEventListener('click', () => start('Keep going.')); foot.append(b); }
  add(foot, r.box);
  S.run = null;
  browser.end();
  lookAtTab();
}
function stopRun(note = '') {
  const r = S.run;
  if (!r) return;
  browser.stop();
  send({ type: 'stop', run: r.id });
  finish({ note: note || 'Stopped.' });
}

// ------------------------------------------------------------------ asking first
function askPerson({ text, risk, site, target, list }) {
  const r = S.run;
  return new Promise((resolve, reject) => {
    r.waiting = true; tick();
    const g = make('div', 'gate'), row = make('div');
    g.append(make('p', '', text + '?'));
    if (list?.length > 1 || list?.[0]?.to) {              // everything that would happen, the ones to look at twice first
      const ul = make('ul', 'many');
      ul.tabIndex = 0;
      for (const it of [...list].sort((x, y) => !!y.risk - !!x.risk)) {
        const li = make('li', it.risk ? 'mind' : '', it.text);
        if (it.to) li.append(make('b', '', it.to));
        if (it.risk) li.append(make('small', '', RISK_WORDS[it.risk]));
        ul.append(li);
      }
      g.append(ul);
    } else if (risk) g.append(make('p', 'why', RISK_WORDS[risk]));
    const b = (t, cls, val) => { const x = make('button', cls, t); x.type = 'button'; x.addEventListener('click', () => done(val)); row.append(x); return x; };
    b('Do it', 'main', 'yes'); b('Skip', '', 'no');
    if (!risk && site) b(`Allow all on ${site}`, '', 'site').title = 'For this task only. Settings can allow a site for good.';
    g.append(row);
    add(g, r.box);
    $('log').scrollTop = $('log').scrollHeight;
    const close = () => { g.remove(); r.waiting = false; r.gate = null; closeBubble(); browser.top('unring').catch(() => {}); };
    const done = (val) => { if (r.gate) { close(); tick(); resolve(val); } };
    r.gate = { answer: done, close: () => { close(); reject(new Stopped()); } };
    if (target) {
      browser.top('outline', target.frame === 0 ? { ref: target.ref, doc: target.doc } : { rect: target.rect }).catch(() => {});
      // Money, sending and deleting are only ever confirmed here, never in the page.
      if (!risk && target.rect) showBubble({ mode: 'ask', text, site }, browser.tab, { rect: target.rect, ...(target.frame === 0 ? { ref: target.ref, doc: target.doc } : {}) }, 120);
    }
  });
}

// ------------------------------------------------------------------ pointing at things
async function startPicking() {
  if (S.run) return;
  await lookAtTab();
  if (!S.tab || offLimits(S.tab.url)) return;
  closePops();
  browser.use(S.tab.id);
  try {
    await browser.inject();
    await browser.top('startPicker', { theme: S.settings.theme });
    S.picking = S.tab.id;
    send({ type: 'prepare' });
  } catch (e) { S.picking = 0; $('whereText').textContent = "The browser doesn't let extensions use this page."; return; }
  update();
}
function stopPicking() { S.picking = 0; browser.top('stopPicker').catch(() => {}); update(); }

async function picked(p, more) {
  if (!more) S.picking = 0;
  p.n = S.nextPick++;
  S.picks.push(p);
  drawPicks();
  const ask = ++S.suggest;
  if (S.state?.using?.vision && (p.kind === 'picture' || p.kind === 'area')) {
    p.shot = browser.picture({ rect: p.rect, max: 1024 }).then((i) => { p.image = i; }, () => {});
    await p.shot;                       // before the small window opens on top of it
    if (S.run || ask !== S.suggest || !S.picks.includes(p)) return;
  }
  if (more) return;
  showBubble({ mode: 'pick', word: p.word, label: S.picks.length > 1 ? `${p.label} (+${S.picks.length - 1} more)` : p.label, quick: quickFor(p) }, S.tab.id, { rect: p.rect, ref: p.ref || undefined, doc: p.doc }, 150, ask);
  if (S.settings.ideas && S.state?.using?.loaded) send({ type: 'suggest', id: ask, pick: { kind: p.kind, line: p.line, text: p.text.slice(0, 1200) }, title: S.tab.title, site: siteOf(S.tab.url) });
}
function quickFor(p) {
  const sees = !!S.state?.using?.vision;
  const q = {
    field: ['What should I put here?', 'Fill this in for me'], button: ['Click this', 'What does this do?'], link: ['Open this and sum it up', 'Open this'],
    picture: sees ? ['Describe this picture', 'Read the text in this picture'] : ['What is this?'], form: ['Fill in this form with me', 'What does this form ask for?'],
    table: ['Give me this as CSV', 'What stands out here?'], list: ['Sum this up', 'Turn this into a table'], text: ['Sum this up', 'Explain this simply', 'Translate this to English'], area: ['What is this?', 'Sum this up'],
  }[p.kind] || ['What is this?'];
  return q.map((text) => ({ text }));
}
function moreIdeas(items) {
  const b = S.bubble, have = b.model.quick.map((q) => q.text.toLowerCase());
  const own = items.filter((t) => !have.includes(t.toLowerCase())).slice(0, 3).map((text) => ({ text, own: true }));
  b.model.quick = [...own, ...b.model.quick].slice(0, 5);
  chrome.runtime.sendMessage({ to: 'bubble', key: b.key, quick: b.model.quick }).catch(() => {});
}
function drawPicks() {
  const c = $('chips');
  c.hidden = !S.picks.length;
  c.replaceChildren(...S.picks.map((p) => {
    const e = make('span', 'chip'), x = make('button', '', '✕');
    x.type = 'button'; x.setAttribute('aria-label', 'Remove');
    x.addEventListener('click', () => { S.picks = S.picks.filter((q) => q !== p); if (!S.picks.length) S.nextPick = 1; drawPicks(); });
    e.append(make('b', '', p.n), make('span', '', `${p.word} ${p.label}`), x);
    return e;
  }));
  browser.top('showPicks', { list: S.picks.map((p) => ({ n: p.n, ref: p.ref, doc: p.doc, area: p.area })) }).catch(() => {});
}
function dropPicks() { if (!S.picks.length) { S.nextPick = 1; return; } S.picks = []; S.nextPick = 1; drawPicks(); }

function showBubble(model, tabId, at, height, ask = 0) {
  const key = token();
  S.bubble = { key, model, tabId, ask };
  browser.top('openBubble', { src: chrome.runtime.getURL('bubble.html') + '#' + key, height, ...at }, tabId).catch(() => {});
}
function closeBubble() {
  const b = S.bubble;
  if (!b) return;
  S.bubble = null;
  browser.call(0, 'closeBubble', {}, b.tabId).catch(() => {});
}

chrome.runtime.onMessage.addListener((m, from, reply) => {
  if (m?.to !== 'panel') return undefined;
  if (m.kind === 'pending') { takePending(); return undefined; }
  if (m.kind === 'picked') { if (from.tab?.id === S.picking && m.pick) picked(m.pick, m.more); return undefined; }
  if (m.kind === 'pickstop') { if (from.tab?.id === S.picking) { S.picking = 0; update(); } return undefined; }
  const b = S.bubble;
  if (!b || m.key !== b.key || from.id !== chrome.runtime.id) return undefined;
  switch (m.kind) {
    case 'bubble-ready': reply({ ...b.model, theme: S.settings.theme }); break;
    case 'bubble-size': browser.call(0, 'sizeBubble', { height: Number(m.height) || 150 }, b.tabId).catch(() => {}); break;
    case 'bubble-close': if (b.model.mode === 'ask') S.run?.gate?.answer('no'); else { closeBubble(); $('say').focus(); } break;
    case 'do': closeBubble(); start(String(m.text || '')); break;
    case 'answer': if (b.model.mode === 'ask' && ['yes', 'no', 'site'].includes(m.answer)) S.run?.gate?.answer(m.answer); break;
    default:
  }
  return undefined;
});

// What the right-click menu or the keyboard shortcut asked for.
async function takePending() {
  const { pending } = await chrome.storage.session.get('pending');
  if (!pending || Date.now() - pending.at > 15000) return;
  const w = await chrome.windows.getCurrent().catch(() => null);
  if (w && pending.windowId !== w.id) return;
  await chrome.storage.session.remove('pending');
  if (S.run) return;
  await lookAtTab();
  if (pending.kind === 'pick') { startPicking(); return; }
  S.picks.push({ n: S.nextPick++, kind: 'text', word: 'text', label: pending.text.slice(0, 60), line: 'words the user selected', text: pending.text, ref: 0 });
  drawPicks();
  $('say').focus();
}

// ------------------------------------------------------------------ words with a little formatting (built as nodes, never as HTML)
function inline(text, to) {
  const re = /(`+)([\s\S]+?)\1|\*\*([\s\S]+?)\*\*|__([^_]+?)__|(?<![\w*])\*(?!\s)([^*\n]+?)\*(?!\w)|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/g;
  let at = 0;
  for (const m of text.matchAll(re)) {
    if (m.index > at) to.append(text.slice(at, m.index));
    if (m[2] !== undefined) to.append(make('code', '', m[2]));
    else if (m[3] !== undefined || m[4] !== undefined) { const b = make('strong'); inline(m[3] ?? m[4], b); to.append(b); }
    else if (m[5] !== undefined) { const i = make('em'); inline(m[5], i); to.append(i); }
    else { const a = make('a', '', m[6] || m[8]); a.href = m[7] || m[8]; a.target = '_blank'; a.rel = 'noreferrer'; to.append(a); }
    at = m.index + m[0].length;
  }
  if (at < text.length) to.append(text.slice(at));
}
function markdown(src, to) {
  to.replaceChildren();
  const ls = src.replace(/\r/g, '').split('\n');
  const cells = (l) => l.trim().replace(/^\||\|$/g, '').split(/(?<!\\)\|/).map((c) => c.trim());
  for (let i = 0; i < ls.length;) {
    const l = ls[i];
    if (!l.trim()) { i++; continue; }
    const fence = l.match(/^\s*(```+|~~~+)/);
    if (fence) {
      const body = []; i++;
      while (i < ls.length && !ls[i].trim().startsWith(fence[1])) body.push(ls[i++]);
      i++;
      const p = make('pre'); p.append(make('code', '', body.join('\n'))); to.append(p); continue;
    }
    const h = l.match(/^\s*(#{1,6})\s+(.*)/);
    if (h) { const e = make(h[1].length < 3 ? 'h2' : h[1].length === 3 ? 'h3' : 'h4'); inline(h[2].replace(/\s#+$/, ''), e); to.append(e); i++; continue; }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(l)) { i++; continue; }
    if (l.includes('|') && i + 1 < ls.length && /^\s*\|?\s*:?-{2,}/.test(ls[i + 1]) && ls[i + 1].includes('-')) {
      const t = make('table'), head = make('tr'); cells(l).forEach((c) => { const e = make('th'); inline(c, e); head.append(e); }); t.append(head); i += 2;
      while (i < ls.length && ls[i].includes('|') && ls[i].trim()) { const r = make('tr'); cells(ls[i++]).forEach((c) => { const e = make('td'); inline(c, e); r.append(e); }); t.append(r); }
      const w = make('div', 'tbl'); w.append(t); to.append(w); continue;
    }
    if (/^\s*([-*+•]|\d+[.)])\s+/.test(l)) {
      const stack = [];
      while (i < ls.length) {
        const m = ls[i].match(/^(\s*)([-*+•]|\d+[.)])\s+(.*)/);
        if (!m) { if (ls[i].trim() && /^\s{2,}/.test(ls[i]) && stack.length) { const li = stack[stack.length - 1].el.lastElementChild; li.append(make('br')); inline(ls[i].trim(), li); i++; continue; } break; }
        const depth = m[1].length;
        while (stack.length > 1 && depth < stack[stack.length - 1].depth) stack.pop();
        if (!stack.length || depth > stack[stack.length - 1].depth + 1) {
          const el = make(/\d/.test(m[2]) ? 'ol' : 'ul');
          if (/\d/.test(m[2])) el.start = parseInt(m[2], 10);
          (stack.length ? stack[stack.length - 1].el.lastElementChild : to).append(el);
          stack.push({ depth, el });
        }
        const li = make('li'); inline(m[3], li); stack[stack.length - 1].el.append(li); i++;
      }
      continue;
    }
    if (/^\s*>/.test(l)) { const q = make('blockquote'), b = []; while (i < ls.length && /^\s*>/.test(ls[i])) b.push(ls[i++].replace(/^\s*>\s?/, '')); markdown(b.join('\n'), q); to.append(q); continue; }
    const p = make('p'); let first = true;
    while (i < ls.length && ls[i].trim() && (first || !/^\s*(```|~~~|#{1,6}\s|>|[-*+•]\s|\d+[.)]\s)/.test(ls[i]))) { if (!first) p.append(make('br')); inline(ls[i++].trim(), p); first = false; }
    to.append(p);
  }
}

// ------------------------------------------------------------------ wiring
function grow() { const t = $('say'); t.style.height = 'auto'; t.style.height = Math.min(t.scrollHeight, 180) + 'px'; }
let warmed = 0;
$('say').addEventListener('input', () => { grow(); update(); if (Date.now() - warmed > 60000 && $('say').value.trim()) { warmed = Date.now(); send({ type: 'prepare' }); } });
$('say').addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!S.run) start($('say').value); } });
$('send').addEventListener('click', () => (S.run ? stopRun() : start($('say').value)));
$('pickBtn').addEventListener('click', () => (S.picking ? stopPicking() : startPicking()));
$('mode').addEventListener('change', (e) => keep({ mode: e.target.value }));
$('modelBtn').addEventListener('click', () => { if (S.port) { openPop($('modelBtn'), $('modelPop')); send({ type: 'refresh' }); } });
$('cant').querySelector('button').addEventListener('click', (e) => { e.stopPropagation(); openPop($('modelBtn'), $('modelPop')); });
$('setBtn').addEventListener('click', () => openPop($('setBtn'), $('setPop')));
$('newBtn').addEventListener('click', () => {
  if (S.run) stopRun();
  send({ type: 'new' }); dropPicks(); closePops(); closeBubble();
  $('log').querySelectorAll('.turn,.me').forEach((n) => n.remove());
  if (S.port) $('empty').hidden = false;
  $('say').focus();
});
$('hostSel').addEventListener('change', (e) => { send({ type: 'set', host: e.target.value || null }); $('modelName').textContent = 'Looking for your models…'; $('modelWhere').textContent = ''; });
$('effSel').addEventListener('change', (e) => send({ type: 'set', effort: e.target.value }));
$('siteSel').addEventListener('change', (e) => { const site = siteOf(S.tab?.url || ''); if (!site) return; const sites = { ...S.settings.sites }; if (e.target.value) sites[site] = e.target.value; else delete sites[site]; keep({ sites }); });
$('realIn').addEventListener('change', (e) => keep({ realInput: e.target.checked }));
$('ideas').addEventListener('change', (e) => keep({ ideas: e.target.checked }));
$('retry').addEventListener('click', connect);
$('fav').addEventListener('error', () => { $('fav').hidden = true; });
document.addEventListener('keydown', (e) => { if (e.key !== 'Escape') return; if (!$('modelPop').hidden || !$('setPop').hidden) closePops(); else if (S.run) stopRun(); else if (S.picking) stopPicking(); });
document.addEventListener('click', (e) => { if (!e.target.closest('.pop,#modelBtn,#setBtn')) closePops(); });
for (const b of document.querySelectorAll('.starts button')) b.addEventListener('click', () => (b.dataset.say ? start(b.dataset.say) : startPicking()));
chrome.tabs.onActivated.addListener(({ tabId }) => {
  if (S.picking && S.picking !== tabId) stopPicking();
  if (S.bubble?.model.mode === 'pick' && S.bubble.tabId !== tabId) closeBubble();
  lookAtTab();
});
chrome.tabs.onUpdated.addListener((id, ch) => {
  if (id !== S.tab?.id || !(ch.title || ch.url || ch.favIconUrl)) return;
  if (ch.url && !S.run) { S.picking = 0; if (S.bubble?.model.mode === 'pick') S.bubble = null; dropPicks(); }
  lookAtTab();
});
window.addEventListener('pagehide', () => { browser.stop(); browser.end(); if (S.tab) browser.call(0, 'clear', {}, S.tab.id).catch(() => {}); });

await loadSettings();
await lookAtTab();
connect();
grow();
takePending();
