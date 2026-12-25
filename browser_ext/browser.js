/* browser.js: the hands. Turns one tool call from the model into something that happens in a tab,
 * after asking the person where that's needed, and reads the page back.
 *
 * Input is the browser's own (chrome.debugger -> Input.*), so sites get real clicks and keys; when
 * that can't be had (DevTools-only pages, a frame from another site) the page script does it instead.
 */
import { badScheme, offLimits, riskOf, siteOf, toAddress } from './rules.js';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const AD_FRAMES = /doubleclick|googlesyndication|adservice|adnxs|taboola|outbrain|amazon-adsystem|criteo|recaptcha|hcaptcha|challenges\.cloudflare|googletagmanager/i;
const FRAME_STEP = 10000;             // frame k numbers its controls from k * 10000
const KEYS = {
  enter: ['Enter', 'Enter', 13, '\r'], escape: ['Escape', 'Escape', 27], esc: ['Escape', 'Escape', 27], tab: ['Tab', 'Tab', 9], backspace: ['Backspace', 'Backspace', 8], delete: ['Delete', 'Delete', 46],
  space: [' ', 'Space', 32, ' '], arrowup: ['ArrowUp', 'ArrowUp', 38], arrowdown: ['ArrowDown', 'ArrowDown', 40], arrowleft: ['ArrowLeft', 'ArrowLeft', 37], arrowright: ['ArrowRight', 'ArrowRight', 39],
  up: ['ArrowUp', 'ArrowUp', 38], down: ['ArrowDown', 'ArrowDown', 40], left: ['ArrowLeft', 'ArrowLeft', 37], right: ['ArrowRight', 'ArrowRight', 39],
  home: ['Home', 'Home', 36], end: ['End', 'End', 35], pageup: ['PageUp', 'PageUp', 33], pagedown: ['PageDown', 'PageDown', 34],
};
for (let i = 1; i <= 12; i++) KEYS['f' + i] = ['F' + i, 'F' + i, 111 + i];

export class Stopped extends Error { constructor() { super('stopped'); } }

/* hooks: ask({text, risk, site, target}) -> 'yes' | 'no' (rejects with Stopped)
 *        note(text) a line for the person; asked() what they asked for; settings() {mode, sites, realInput, theme} */
export class Browser {
  constructor(hooks) {
    this.h = hooks;
    this.tab = 0;                     // the tab being worked in
    this.tabs = [];                   // it, and the tabs opened from it: nothing else is ever touched
    this.docs = new Map();            // frame id -> {k, doc}
    this.attached = new Set();
    this.noInput = false;
    this.okSites = new Set();         // allowed for this task only
    this.working = false;
    this.stopped = false;
    this.dialog = null;
    this.opened = null;
    const born = (id, from) => {
      if (!this.working || !from || !this.tabs.includes(from)) return;
      if (!this.tabs.includes(id)) this.tabs.push(id);
      this.opened = id;
    };
    chrome.tabs.onCreated.addListener((t) => born(t.id, t.openerTabId));
    chrome.webNavigation.onCreatedNavigationTarget.addListener((d) => born(d.tabId, d.sourceTabId));   // the browser doesn't always name the opener
    chrome.tabs.onRemoved.addListener((id) => {
      this.attached.delete(id);
      if (!this.tabs.includes(id)) return;
      this.tabs = this.tabs.filter((t) => t !== id);
      if (this.tab === id) { this.docs.clear(); this.tab = this.tabs[this.tabs.length - 1] || 0; }
    });
    chrome.debugger.onDetach.addListener((src, why) => {
      if (!src.tabId || !this.attached.delete(src.tabId)) return;
      if (why === 'canceled_by_user' && this.working) this.h.cancelled();
    });
    chrome.debugger.onEvent.addListener((src, method, p) => {
      if (!this.attached.has(src.tabId)) return;
      if (method === 'Page.javascriptDialogOpening') {
        let done; const closed = new Promise((r) => { done = r; });
        this.dialog = { text: p.message, kind: p.type, closed, done };
        this.h.note(`The page is asking: “${(p.message || p.type).slice(0, 200)}”. Answer it in the page to go on.`);
      } else if (method === 'Page.javascriptDialogClosed' && this.dialog) {
        this.dialogSaid = `The page showed a message: "${this.dialog.text}". The user answered ${p.result ? 'OK' : 'Cancel'}.`;
        this.dialog.done(); this.dialog = null;
      }
    });
  }

  // ------------------------------------------------------------------ a task
  use(tabId) {
    if (this.tab !== tabId) { this.docs.clear(); this.tab = tabId; }
    if (!this.tabs.includes(tabId)) this.tabs = [tabId];
  }
  async begin(tabId) {
    this.stopped = false; this.working = true; this.noInput = false; this.dialogSaid = ''; this.opened = null;
    this.okSites.clear();
    this.use(tabId);
    this.tabs = [tabId];
    await this.show(true);
  }
  async end() {
    this.working = false;
    for (const id of [...this.tabs]) await this.top('show', { working: false }, id).catch(() => {});
    for (const id of [...this.attached]) { this.attached.delete(id); await chrome.debugger.detach({ tabId: id }).catch(() => {}); }
  }
  stop() { this.stopped = true; if (this.dialog) this.dialog.done(); }
  guard() { if (this.stopped) throw new Stopped(); }
  async info() { const t = await chrome.tabs.get(this.tab); return { id: t.id, url: t.url || t.pendingUrl || '', title: t.title || '', status: t.status }; }

  // ------------------------------------------------------------------ talking to the page
  async inject(tabId = this.tab) {
    await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, files: ['page.js'], injectImmediately: true })
      .catch(() => chrome.scripting.executeScript({ target: { tabId }, files: ['page.js'], injectImmediately: true }));
  }
  async call(frameId, name, args = {}, tabId = this.tab, ms = 15000) {
    const base = frameId === 0 ? 0 : (this.docs.get(frameId)?.k || 0) * FRAME_STEP;
    const once = async () => {
      const run = chrome.scripting.executeScript({
        target: { tabId, frameIds: [frameId] }, injectImmediately: true,
        func: (n, a) => (globalThis.__aiSuitePage ? globalThis.__aiSuitePage.call(n, a) : { missing: true }), args: [name, { ...args, base }],
      });
      const late = sleep(ms).then(() => { throw new Error('The page didn’t answer.'); });
      const [r] = await Promise.race([run, late]);
      return r?.result ?? {};
    };
    let r = await once();
    if (r.missing) { await this.inject(tabId); r = await once(); }
    return r;
  }
  top(name, args, tabId) { return this.call(0, name, args, tabId); }
  frameOf(ref) {
    const k = Math.floor(ref / FRAME_STEP);
    if (!k) return 0;
    for (const [id, f] of this.docs) if (f.k === k) return id;
    return -1;
  }
  async show(working) { await this.top('show', { working, theme: this.h.settings().theme }).catch(() => {}); }

  // ------------------------------------------------------------------ the page as the model sees it
  async view(max = 9000) {
    this.guard();
    if (!this.tab) return { text: 'There is no tab open to work in any more.', url: '', title: '' };
    const t = await this.info();
    const off = offLimits(t.url);
    if (off) return { text: `This tab shows ${off}, which can't be read or used from here. Use go_to to open a website.`, url: '', title: t.title, off };
    if (this.h.settings().sites[siteOf(t.url)] === 'never') return { text: `The user doesn't want ${siteOf(t.url)} to be read or used.`, url: t.url, title: t.title, off: 'blocked' };
    let frames = [];
    try { frames = (await chrome.webNavigation.getAllFrames({ tabId: this.tab })) || []; } catch { /* top only */ }
    const kids = frames.filter((f) => f.frameId !== 0 && !f.errorOccurred && /^(https?:|about:(srcdoc|blank))/.test(f.url) && !AD_FRAMES.test(f.url)).slice(0, 12);
    const main = await this.top('snapshot', { max });
    if (main.error) throw new Error(main.what || main.error);
    this.docs.set(0, { k: 0, doc: main.doc });
    const parts = [main.text || '(nothing to read on screen)'];
    let room = max - (main.text || '').length;
    let used = 0;
    for (const f of kids) {
      if (used >= 4 || room < 300) break;
      let k = this.docs.get(f.frameId)?.k;
      if (!k) { k = 1 + Math.max(0, ...[...this.docs.values()].map((d) => d.k)); this.docs.set(f.frameId, { k, doc: '' }); }
      const s = await this.call(f.frameId, 'snapshot', { max: Math.min(room, Math.max(1500, max * 0.35)) }, this.tab, 4000).catch(() => null);
      if (!s || s.error || !s.text || s.size[0] < 80 || s.size[1] < 40 || (!s.controls && s.words < 60)) continue;
      this.docs.get(f.frameId).doc = s.doc;
      parts.push(`-- inside an embedded page (${siteOf(f.url) || 'same site'}):\n${s.text}`);
      room -= s.text.length; used++;
    }
    const sc = main.scroll, screens = Math.max(1, Math.ceil(sc.height / Math.max(1, sc.view)));
    const head = [];
    if (this.tabs.length > 1) {
      const names = await Promise.all(this.tabs.map((id) => chrome.tabs.get(id).then((x) => x.title || x.url, () => 'closed')));
      head.push('Tabs: ' + names.map((n, i) => `${i + 1} "${n.slice(0, 40)}"${this.tabs[i] === this.tab ? ' (this one)' : ''}`).join(', '));
    }
    if (screens > 1) {
      const at = Math.min(screens, Math.floor((sc.top + sc.view * 0.5) / sc.view) + 1);
      head.push(`Screen ${at} of about ${screens}${sc.top > 40 ? `, more above${main.above ? ` (${main.above} controls)` : ''}` : ''}${sc.top + sc.view < sc.height - 40 ? `, more below${main.below ? ` (${main.below} controls)` : ''}` : ''}. Only this screen is listed; read_page gives the text of the whole page.`);
    }
    if (t.status === 'loading') head.push('(still loading)');
    const tail = main.further?.length ? [`Further down this page: ${main.further.join(' · ')}`] : [];
    return { text: [...head, ...parts, ...tail, ...(main.notes || []).map((n) => `(${n})`)].join('\n'), url: t.url, title: t.title, more: screens > 1 };
  }

  // ------------------------------------------------------------------ real input
  async cmd(method, params = {}, ms = 4000) {
    const run = chrome.debugger.sendCommand({ tabId: this.tab }, method, params);
    run.catch(() => {});
    const wait = [run, sleep(ms).then(() => { throw new Error('input timed out'); })];
    if (this.dialog) return undefined;
    return Promise.race(wait);
  }
  async realInput() {
    if (this.noInput || !this.h.settings().realInput) return false;
    if (this.attached.has(this.tab)) return true;
    try {
      await chrome.debugger.attach({ tabId: this.tab }, '1.3');
      this.attached.add(this.tab);
      await this.cmd('Page.enable');
      await this.cmd('Emulation.setFocusEmulationEnabled', { enabled: true }).catch(() => {});
      await sleep(350);                 // the browser's "is debugging" bar moves the page down a little
      return true;
    } catch (e) {
      this.noInput = true;
      return false;
    }
  }
  async mouse(p, twice) {
    const at = { x: p.x, y: p.y, pointerType: 'mouse' };           // page pixels: the browser applies its zoom itself
    await this.cmd('Input.dispatchMouseEvent', { type: 'mouseMoved', ...at });
    await sleep(30);
    for (let n = 1; n <= (twice ? 2 : 1); n++) {
      await this.cmd('Input.dispatchMouseEvent', { type: 'mousePressed', ...at, button: 'left', buttons: 1, clickCount: n });
      await sleep(40);
      const up = this.cmd('Input.dispatchMouseEvent', { type: 'mouseReleased', ...at, button: 'left', buttons: 0, clickCount: n });
      await Promise.race([up.catch(() => {}), this.dialogOpens()]);     // confirm() holds the release until it's answered
    }
  }
  dialogOpens() { return new Promise((r) => { let n = 0; const t = setInterval(() => { if (this.dialog || ++n > 40) { clearInterval(t); r(); } }, 100); }); }
  async key(name, mods) {
    const k = KEYS[name.toLowerCase()] || (name.length === 1 ? [name, /[a-z]/i.test(name) ? 'Key' + name.toUpperCase() : '', name.toUpperCase().charCodeAt(0), name] : null);
    if (!k) return null;
    const modifiers = (mods.alt ? 1 : 0) | (mods.ctrl ? 2 : 0) | (mods.meta ? 4 : 0) | (mods.shift ? 8 : 0);
    if (await this.realInput()) {
      const o = { key: k[0], code: k[1], windowsVirtualKeyCode: k[2], nativeVirtualKeyCode: k[2], modifiers };
      const text = modifiers & 7 ? undefined : k[3];
      await this.cmd('Input.dispatchKeyEvent', { type: text ? 'keyDown' : 'rawKeyDown', ...o, ...(text ? { text, unmodifiedText: text } : {}), ...(mods.ctrl && name.toLowerCase() === 'a' ? { commands: ['selectAll'] } : {}) });
      const up = this.cmd('Input.dispatchKeyEvent', { type: 'keyUp', ...o });
      await Promise.race([up.catch(() => {}), this.dialogOpens()]);
    } else {
      for (const id of this.docs.keys()) {
        const f = await this.call(id, 'focused').catch(() => null);
        if (id === 0 || f?.facts) { await this.call(id, 'keyHere', { key: k[0], code: k[1], ...mods }); if (f?.facts) break; }
      }
    }
    return k[0];
  }

  /* Wait until the page is ready for the next look: navigation done, then a quiet moment. */
  async settle(before) {
    await sleep(180);
    const t0 = Date.now();
    for (;;) {
      this.guard();
      if (this.dialog) await this.dialog.closed;
      const t = await chrome.tabs.get(this.tab).catch(() => null);
      if (!t || t.status === 'complete' || Date.now() - t0 > 12000) break;
      await sleep(150);
    }
    this.guard();
    await this.call(0, 'quiet', {}, this.tab, 4000).catch(() => {});
    let said = '';
    if (this.opened && this.tabs.includes(this.opened)) {
      const id = this.opened; this.opened = null;
      await this.show(false);
      this.docs.clear(); this.tab = id;
      for (let i = 0; i < 40; i++) { this.guard(); const t = await chrome.tabs.get(id).catch(() => null); if (!t || (t.status === 'complete' && t.url)) break; await sleep(200); }
      said += ' It opened a new tab, which is the one you see now.';
    }
    const now = await this.info().catch(() => null);
    if (now && (!before || now.url !== before.url || said)) await this.call(0, 'fill', {}, this.tab, 5000).catch(() => {});
    if (now && before && now.url !== before.url && !said) said += ` The page is now ${now.url.slice(0, 160)}.`;
    if (now && before && now.url === before.url && before.sig !== undefined) {
      const sig = await this.sig();
      if (sig === before.sig) said += ' Nothing on the page seems to have changed.';
    }
    if (this.dialogSaid) { said += ' ' + this.dialogSaid; this.dialogSaid = ''; }
    await this.show(true);
    return said;
  }
  async sig() {
    const s = await this.top('snapshot', { max: 20000 }).catch(() => null);
    return s ? `${s.text}|${s.scroll?.top}` : '';
  }
  async before() { const t = await this.info(); return { url: t.url, sig: await this.sig() }; }

  // ------------------------------------------------------------------ asking
  async permit(kind, facts, text, more = {}) {
    this.guard();
    const s = this.h.settings();
    const site = more.site || siteOf((await this.info()).url);
    if (s.sites[site] === 'never') return `The user doesn't want ${site} to be used. Don't try again; tell them.`;
    const risk = riskOf(kind, facts, { ...more, asked: this.h.asked() });
    if (!risk && (s.mode === 'auto' || s.sites[site] === 'always' || this.okSites.has(site))) return '';
    const answer = await this.h.ask({ text, risk, site, target: more.target || null });
    this.guard();
    if (answer === 'site') this.okSites.add(site);
    if (answer === 'yes' || answer === 'site') return '';
    return 'The user said no to this. Do not try it again. Ask them what they want instead, or finish.';
  }

  // ------------------------------------------------------------------ one tool call
  async act(name, a) {
    const f = this['do_' + name];
    if (!f) return { ok: false, text: `There is no tool called ${name}.` };
    this.guard();
    if (!this.tab) return { ok: false, text: 'The tab was closed.' };
    if (!['go_to', 'open_tab', 'switch_tab', 'wait', 'go_back'].includes(name)) {
      const off = offLimits((await this.info()).url);
      if (off) return { ok: false, text: `This tab shows ${off}, which can't be used from here. Use go_to to open a website.` };
    }
    try { return await f.call(this, a || {}); } catch (e) {
      if (e instanceof Stopped || this.stopped) throw new Stopped();
      const m = String((e && e.message) || e);
      if (/No tab with id|tab was closed/i.test(m)) return { ok: false, text: 'The tab was closed.' };
      if (/Cannot access|cannot be scripted|extensions gallery|permission/i.test(m)) return { ok: false, text: "The browser doesn't let extensions use this page." };
      return { ok: false, text: `That didn't work: ${m}` };
    }
  }

  async target(ref) {
    ref = Number(ref);
    if (!Number.isInteger(ref) || ref < 1) return { fail: { ok: false, text: 'Give the number of a control, as shown in [brackets] in the page view.' } };
    const frame = this.frameOf(ref);
    if (frame < 0) return { fail: this.lost(ref) };
    const doc = this.docs.get(frame)?.doc;
    const l = await this.call(frame, 'locate', { ref, doc });
    if (l.error === 'gone' || l.error === 'moved') return { fail: this.lost(ref) };
    if (l.error) return { fail: { ok: false, text: `That didn't work: ${l.what || l.error}` } };
    return { ref, frame, doc: l.doc, ...l };
  }
  lost(ref) { return { ok: false, text: `There is no control ${ref} on the page now (the page changed). Pick one from the newest page view.` }; }
  label(t) { const { name, near, role } = t.facts; return (name ? `“${name.slice(0, 80)}”` : `the ${role}`) + (near ? ` (${near})` : ''); }

  async do_click(a) {
    const t = await this.target(a.target);
    if (t.fail) return t.fail;
    const f = t.facts;
    if (f.role === 'dropdown') return { ok: false, text: `${this.label(t)} is a dropdown list. Use choose_option with the option you want.` };
    if (f.role === 'file chooser') return { ok: false, text: 'That opens a file picker, which only the user can use. Ask them to choose the file.' };
    if (f.disabled) return { ok: false, text: `${this.label(t)} is disabled right now. Something else has to be filled in or chosen first.` };
    if (!t.point && t.covered) return { ok: false, text: `${this.label(t)} can't be clicked: it is covered by "${t.covered}". Deal with that first.` };
    if (f.href && badScheme(f.href) && !/^javascript:/i.test(f.href)) return { ok: false, text: 'That link leads somewhere this can’t go.' };
    const text = `${a.twice ? 'Double-click' : 'Click'} ${this.label(t)}`;
    const no = await this.permit('click', f, text, { target: t });
    if (no) return { ok: false, text: no, said: 'no' };
    return this.press(t, a.twice, text);
  }
  async press(t, twice, text) {
    const before = await this.before();
    const real = t.point && await this.realInput();
    // Asking may have taken a while, and the debugging bar moves the page: look where it is now.
    const again = await this.call(t.frame, 'locate', { ref: t.ref, doc: t.doc });
    if (again.error) return this.lost(t.ref);
    if (again.rect) await this.top('outline', t.frame === 0 ? { ref: t.ref, doc: t.doc } : { rect: again.rect });
    if (again.point) await this.top('pointAt', { ...again.point, press: true });
    if (real && again.point) await this.mouse(again.point, twice);
    else await this.call(t.frame, 'clickHere', { ref: t.ref, doc: t.doc, twice });
    const said = await this.settle(before);
    await this.top('unring').catch(() => {});
    return { ok: true, text: `${twice ? 'Double-clicked' : 'Clicked'} ${this.label(t)}.${said}`, did: text };
  }

  async do_type_text(a) {
    const t = await this.target(a.target);
    if (t.fail) return t.fail;
    const f = t.facts, words = String(a.text ?? '');
    if (f.secret) return { ok: false, text: `That field is for ${f.secret}. Only the user may fill it in. Ask them to do it, then carry on.`, tell: `This needs ${f.secret}. Please fill it in on the page yourself, then tell me to go on.` };
    if (f.role === 'dropdown') return this.do_choose_option({ target: a.target, option: words });
    if (!f.editable && !['input', 'textarea'].includes(f.tag)) {
      // A label or wrapper: fine if there's a field inside, otherwise say so.
      const has = await this.call(t.frame, 'focusField', { ref: t.ref, doc: t.doc, add: true });
      if (has.error === 'secret') return { ok: false, text: `That field is for ${has.what}. Only the user may fill it in.` };
      const v = await this.call(t.frame, 'focused');
      if (!v.facts || !v.facts.editable) return { ok: false, text: `${this.label(t)} isn't a field you can type in.` };
    }
    const quote = words.length > 90 ? words.slice(0, 88) + '…' : words;
    const text = `Type “${quote}” into ${this.label(t)}${a.press_enter ? ' and press Enter' : ''}`;
    const no = await this.permit('type', f, text, { target: t, enter: !!a.press_enter });
    if (no) return { ok: false, text: no, said: 'no' };
    const before = await this.before();
    const real = await this.realInput();
    const again = await this.call(t.frame, 'locate', { ref: t.ref, doc: t.doc });
    if (again.error) return this.lost(t.ref);
    if (again.rect) await this.top('outline', t.frame === 0 ? { ref: t.ref, doc: t.doc } : { rect: again.rect });
    if (again.point) await this.top('pointAt', { ...again.point, press: true });
    if (real && again.point) { await this.mouse(again.point); await sleep(120); }
    const where = { ref: t.ref, doc: t.doc, add: !!a.add };
    let foc = await this.call(t.frame, 'focusField', where);
    if (foc.error === 'moved' || foc.error === 'gone') {            // clicking it swapped in another field (search boxes do)
      const v = await this.call(t.frame, 'focused');
      if (!v.facts?.editable) return this.lost(t.ref);
      if (v.facts.secret) return { ok: false, text: `That field is for ${v.facts.secret}. Only the user may fill it in.` };
      foc = { ok: true, swapped: true };
    }
    if (foc.error === 'secret') return { ok: false, text: `That field is for ${foc.what}. Only the user may fill it in.` };
    if (foc.error === 'readonly') return { ok: false, text: `${this.label(t)} can't be typed in (it's read-only).` };
    let value = '';
    const want = words.replace(/\s+/g, ' ').trim();
    const holds = (v) => String(v || '').replace(/\s+/g, ' ').includes(want.slice(0, 200));
    if (real && !foc.picker) {
      if (words) await this.cmd('Input.insertText', { text: words });
      else if (foc.had) await this.key('Backspace', {});
      await sleep(140);
      value = foc.swapped ? words : (await this.call(t.frame, 'readField', where)).value;
    } else value = (await this.call(t.frame, 'typeHere', { ...where, text: words })).value;
    if (!foc.swapped && !holds(value) && words && f.type !== 'number') {
      const r = await this.call(t.frame, 'typeHere', { ...where, text: words, force: !foc.picker });
      if (r.refused) return { ok: false, text: `The field didn't take "${quote}". It needs a ${foc.picker} written the standard way (for example ${foc.picker === 'time' ? '14:30' : foc.picker === 'month' ? '2027-03' : '2027-03-25'}).` };
      value = r.value;
    }
    let done = `Typed into ${this.label(t)}, which now has: "${String(value || '').slice(0, 200)}".`;
    if (a.press_enter) { await this.key('Enter', {}); done += ' Pressed Enter.'; }
    const said = await this.settle(a.press_enter ? before : { url: before.url });
    await this.top('unring').catch(() => {});
    return { ok: true, text: done + said, did: text };
  }

  async do_choose_option(a) {
    const t = await this.target(a.target);
    if (t.fail) return t.fail;
    if (t.facts.role !== 'dropdown') return { ok: false, text: `${this.label(t)} isn't a plain dropdown list. Click it to open it, then click the option.` };
    const text = `Choose “${String(a.option).slice(0, 60)}” in ${this.label(t)}`;
    const no = await this.permit('choose', t.facts, text, { target: t });
    if (no) return { ok: false, text: no, said: 'no' };
    const before = await this.info();
    if (t.point) { await this.top('outline', t.frame === 0 ? { ref: t.ref, doc: t.doc } : { rect: t.rect }); await this.top('pointAt', { ...t.point, press: true }); }
    const r = await this.call(t.frame, 'choose', { ref: t.ref, doc: t.doc, option: a.option });
    if (r.error === 'nooption') return { ok: false, text: `There's no such option. The options are: ${r.options.join(' | ')}` };
    if (r.error) return this.lost(t.ref);
    const said = await this.settle(before);
    await this.top('unring').catch(() => {});
    return { ok: true, text: `Chose “${r.chosen}” in ${this.label(t)}.${said}`, did: text };
  }

  async do_press_key(a) {
    const parts = String(a.key || '').split('+').map((s) => s.trim()).filter(Boolean);
    const main = parts.pop() || '', low = parts.map((p) => p.toLowerCase());
    const mods = { ctrl: low.some((p) => /^(ctrl|control)$/.test(p)), shift: low.includes('shift'), alt: low.some((p) => /^(alt|option)$/.test(p)), meta: low.some((p) => /^(cmd|meta|command|win)$/.test(p)) };
    if (!KEYS[main.toLowerCase()] && main.length !== 1) return { ok: false, text: `There's no key called "${a.key}". Use names like Enter, Escape, Tab, ArrowDown, PageDown, or ctrl+a.` };
    if ((mods.ctrl || mods.meta) && /^[wtnqrlpsojhdu]$/i.test(main)) return { ok: false, text: 'That is a browser shortcut and is not available here.' };
    let f = null, frame = 0;
    for (const id of this.docs.keys()) { const r = await this.call(id, 'focused').catch(() => null); if (r?.facts) { f = r.facts; frame = id; break; } }
    if (f?.secret && main.length === 1) return { ok: false, text: `The field in use is for ${f.secret}. Only the user may fill it in.` };
    const std = KEYS[main.toLowerCase()]?.[0] || main;
    const text = `Press ${[...parts, std === ' ' ? 'Space' : std].join('+')}${f?.name ? ` in “${f.name.slice(0, 60)}”` : ''}`;
    const quiet = ['Escape', 'Tab', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'PageUp', 'PageDown', 'Home', 'End'].includes(std);
    if (!quiet) { const no = await this.permit('key', f, text, { key: std }); if (no) return { ok: false, text: no, said: 'no' }; }
    const before = await this.before();
    await this.key(main, mods);
    const said = await this.settle(before);
    return { ok: true, text: `${text.replace(/^Press/, 'Pressed')}.${said}`, did: text, frame };
  }

  async do_scroll(a) {
    const direction = String(a.direction || 'down').toLowerCase();
    const ref = a.target ? Number(a.target) : 0, frame = ref ? this.frameOf(ref) : 0;
    if (frame < 0) return this.lost(ref);
    const r = await this.call(frame, 'scroll', { direction, ref: ref || undefined, doc: ref ? this.docs.get(frame)?.doc : undefined });
    if (r.error === 'direction') return { ok: false, text: 'direction is up, down, top or bottom.' };
    if (r.error) return this.lost(ref);
    await this.call(0, 'quiet', { calm: 250, max: 1500 }, this.tab, 3000).catch(() => {});
    return { ok: true, text: r.moved ? `Scrolled ${direction}.${r.atEnd ? ' This is the end of the page.' : ''}` : `It's already at the ${r.atEnd && direction !== 'up' ? 'bottom' : 'top'}: nothing moved.`, did: `Scrolled ${direction}`, small: true };
  }

  async do_find(a) {
    const out = [];
    let total = 0;
    for (const id of this.docs.keys()) {
      const r = await this.call(id, 'find', { text: a.text }).catch(() => null);
      if (!r || r.error) continue;
      total += r.total;
      for (const h of r.hits) out.push(`${h.line} (${h.where})`);
    }
    const did = `Looked for “${String(a.text).slice(0, 60)}”`;
    if (!out.length) return { ok: true, text: `"${a.text}" isn't on this page.`, did, small: true };
    return { ok: true, text: `Found ${total}${total > out.length ? `, first ${Math.min(14, out.length)}` : ''}:\n${out.slice(0, 14).join('\n')}\n(These numbers work in click, type_text and scroll.)`, did, small: true, keep: true };
  }

  async do_read_page(a) {
    const r = await this.top('readPage', { max: Math.min(Math.max(Number(a.max) || 9000, 1000), 40000), part: Number(a.part) || 1 });
    let text = r.text || '';
    if (text.length < 400) {                                    // the words may sit in an embedded page
      for (const [id, d] of this.docs) if (id && d.doc) { const s = await this.call(id, 'readPage', { max: 6000 }).catch(() => null); if (s?.text && s.text.length > text.length) text += `\n-- embedded page:\n${s.text}`; }
    }
    return { ok: true, text: `${text || '(no text on this page)'}${r.parts > 1 ? `\n(part ${r.part} of ${r.parts}${r.part < r.parts ? `; use read_page with part ${r.part + 1} for more` : ''})` : ''}`, did: r.parts > 1 ? `Read the page (${r.part} of ${r.parts})` : 'Read the page', small: true, keep: true, page: true };
  }

  async do_go_to(a, fresh = false) {
    const where = String(a.address || '').trim();
    if (!where) return { ok: false, text: 'Give a web address, or words to search for.' };
    if (badScheme(where)) return { ok: false, text: "Only web pages can be opened (http or https)." };
    const url = toAddress(where);
    const from = (await this.info()).url;
    const text = url ? `Open ${url.length > 90 ? url.slice(0, 88) + '…' : url}` : `Search the web for “${where.slice(0, 80)}”`;
    if (url) { const no = await this.permit('go', null, text, { address: url, from, site: siteOf(url) }); if (no) return { ok: false, text: no, said: 'no' }; }
    else { const no = await this.permit('search', null, text, { site: 'web search' }); if (no) return { ok: false, text: no, said: 'no' }; }
    if (fresh) {
      const t = await chrome.tabs.create({ url: url || 'about:blank', openerTabId: this.tab, active: true });
      if (!this.tabs.includes(t.id)) this.tabs.push(t.id);
      await this.show(false);
      this.opened = null; this.docs.clear(); this.tab = t.id;
      if (!url) await chrome.search.query({ text: where, tabId: t.id });
    } else if (url) await chrome.tabs.update(this.tab, { url });
    else await chrome.search.query({ text: where, tabId: this.tab });
    await sleep(400);
    await this.settle(null);
    const now = await this.info();
    return { ok: true, text: `Opened ${now.url.slice(0, 200)}.`, did: text };
  }
  do_open_tab(a) { return this.do_go_to(a, true); }

  async do_go_back() {
    const before = await this.info();
    try { await chrome.tabs.goBack(this.tab); } catch { return { ok: false, text: "There's no earlier page to go back to." }; }
    await sleep(300);
    const said = await this.settle({ url: before.url });
    return { ok: true, text: `Went back.${said}`, did: 'Went back' };
  }
  async do_switch_tab(a) {
    const id = this.tabs[Number(a.tab) - 1];
    if (!id) return { ok: false, text: `There are ${this.tabs.length} tabs in this task.` };
    await this.show(false);
    this.docs.clear(); this.tab = id;
    await chrome.tabs.update(id, { active: true });
    await this.settle(null);
    return { ok: true, text: `Now on tab ${a.tab}.`, did: `Switched to tab ${a.tab}`, small: true };
  }
  async do_wait(a) {
    const s = Math.min(Math.max(Number(a.seconds) || 2, 1), 15);
    for (let i = 0; i < s * 5; i++) { this.guard(); await sleep(200); }
    await this.settle(null);
    return { ok: true, text: `Waited ${s} seconds.`, did: `Waited ${s} seconds`, small: true };
  }

  /* A picture of what's on screen. numbered: with each control's number drawn on it. */
  async do_look(a) {
    const image = await this.picture({ numbered: a.numbered !== false });
    if (!image) return { ok: false, text: "A picture of this page couldn't be taken." };
    return { ok: true, text: 'The picture of the screen is attached. The yellow numbers are the control numbers.', did: 'Took a look at the page', small: true, image };
  }
  async picture({ numbered = false, rect = null, max = 1280, tabId = this.tab } = {}) {
    const keep = this.tab;
    if (tabId !== keep) this.tab = tabId;
    try {
      if (numbered) await this.top('mark', { on: true }); else await this.top('hide', { on: true });
      await sleep(120);
      let data = '';
      if (this.attached.has(tabId)) data = (await this.cmd('Page.captureScreenshot', { format: 'png' }, 8000).catch(() => null))?.data || '';
      if (!data) {
        const t = await chrome.tabs.get(tabId);
        if (t.active) data = (await chrome.tabs.captureVisibleTab(t.windowId, { format: 'png' }).catch(() => '')).split(',')[1] || '';
      }
      const size = (await this.top('snapshot', { max: 100 })).size;
      return data ? await shrink(data, max, rect, size) : '';
    } finally {
      await this.top('mark', { on: false }).catch(() => {});
      await this.top('hide', { on: false }).catch(() => {});
      this.tab = keep;
    }
  }
}

async function shrink(b64, max, rect, size) {
  const bin = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  const bmp = await createImageBitmap(new Blob([bin], { type: 'image/png' }));
  const k = size ? bmp.width / size[0] : 1;                     // picture pixels per page pixel
  const s = rect ? { x: Math.max(0, rect.x * k), y: Math.max(0, rect.y * k), w: rect.w * k, h: rect.h * k } : { x: 0, y: 0, w: bmp.width, h: bmp.height };
  s.w = Math.max(1, Math.min(s.w, bmp.width - s.x)); s.h = Math.max(1, Math.min(s.h, bmp.height - s.y));
  const f = Math.min(1, max / Math.max(s.w, s.h));
  const c = new OffscreenCanvas(Math.max(1, Math.round(s.w * f)), Math.max(1, Math.round(s.h * f)));
  c.getContext('2d').drawImage(bmp, s.x, s.y, s.w, s.h, 0, 0, c.width, c.height);
  const blob = await c.convertToBlob({ type: 'image/jpeg', quality: 0.86 });
  const buf = new Uint8Array(await blob.arrayBuffer());
  let out = '';
  for (let i = 0; i < buf.length; i += 0x8000) out += String.fromCharCode(...buf.subarray(i, i + 0x8000));
  return btoa(out);
}
